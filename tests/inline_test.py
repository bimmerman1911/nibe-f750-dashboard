"""Verify estimated inline windows and toggle-controlled power caps."""
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from integration_test import Fixture, Store, engine, load, runtime
from joint_scenarios_test import NOW, MODEL, joint, readings, timeline
from runtime_quality_test import Predictor

inline = load('inline')
work = load('work')


class WindowTests(unittest.TestCase):
    def test_compares_cheapest_usable_windows_and_checks_actual_native_draw(self):
        now = NOW
        slots = timeline(now, count=28, price=lambda i: .3 if 4 <= i <= 5 else 2.)
        states = readings(now, room=18.7, tank=52.)
        states['sensor.vp_degree_minutes_2'].state = '-1200'
        states[engine.REQUIRED].state = '44'
        states[engine.C1].state = '0'
        model = {**MODEL, 'room_min_c': 19., 'inline_room_min_c': 19., 'room_max_c': 21., 'heat_loss_kw_per_k': .22,
                 'heating_lag_hours': .5, 'dhw_morning_completed': True}
        response = {'theta': [.5,.5,.2,1.]}
        commands = {'commands': [{'start': now, 'end': slots[-1]['end'], 'offset': 0, 'dhw_mode': 'Economy'}]}
        base = joint._search(slots, states, now, model, response, strategy='previous', incumbent=commands)

        def replay(trial, kw):
            result = joint._search(trial, states, now, {**model, 'auxiliary_limit_kw': kw}, response,
                                   strategy='previous', incumbent=base)
            self.assertTrue(all(r['inline_kw']==0 for r in result['steps'] if not r['inline_allowed']))
            self.assertTrue(all(0 <= r['inline_kw'] <= 6.5 + 1e-8 for r in result['steps']))
            return result

        self.assertEqual(next(inline.candidate_windows(slots, base, now, now, slots[-1]['end'])),
                         (now+3600, now+4560))
        plan = inline.compare_windows(slots, base, now, now, 6.5, replay, work.PlanningBudget(10))
        self.assertIsNotNone(plan)
        for window in plan['windows']:
            self.assertGreater(window['estimated_kwh'], 0)
            duration_hours = (window['end'] - window['start']) / 3600
            self.assertLessEqual(window['estimated_kwh'], 6.5 * duration_hours + 1e-8)
        result = replay(list(inline.trial_slots(slots, [(w['start'], w['end']) for w in plan['windows']])), 6.5)
        self.assertLess(result['constraint_violation_score'], base['constraint_violation_score'])
        self.assertEqual(plan['power_steps'][-1]['end'], result['horizon_end'])
        costs = load('plan_costs').usage(plan['power_steps'], now, result['horizon_end'])
        self.assertAlmostEqual(costs['sek'], result['model_cost'])

    def test_space_heat_between_the_two_minimums_does_not_trigger_inline_heat(self):
        base = {'model': {'room_min_c': 18.5, 'inline_room_min_c': 18., 'tank_min_c': 42.},
                'morning_shortfall': 0., 'steps': [{'room1': 18.37, 'room2': 19.1, 'water': 45}]}
        self.assertIsNone(inline.compare_windows([], base, NOW, NOW, 6.5, None, work.PlanningBudget()))
        self.assertTrue(inline.needs_inline_heat({**base, 'model': {**base['model'], 'inline_room_min_c': 18.4}}))
        base['steps'][0]['water'] = 41.
        self.assertTrue(inline.needs_inline_heat(base))

    def test_inline_replay_scores_its_floor_without_changing_compressor_commands(self):
        states = readings(room=18.37, tank=52.)
        slots = timeline(NOW, count=2, outdoor=-4.)
        model = {**MODEL, 'room_min_c': 18.5, 'inline_room_min_c': 18., 'heat_loss_kw_per_k': .2}
        commands = {'commands': [{'start': NOW, 'end': slots[-1]['end'], 'offset': 0, 'dhw_mode': 'Economy'}]}
        normal = joint._search(slots, states, NOW, model, strategy='previous', incumbent=commands)
        backup = joint._search(slots, states, NOW, model, strategy='previous', incumbent=commands,
                               assess_inline_comfort=True)
        self.assertEqual(normal['commands'], backup['commands'])
        self.assertEqual(normal['steps'], backup['steps'])
        self.assertGreater(normal['recovery']['rms_deficit_c'], 0)
        self.assertEqual(backup['recovery']['rms_deficit_c'], 0)

    def test_cumulative_plan_covers_distant_cheap_quarters_within_visible_horizon(self):
        cheap = (2, 3, 28, 50)
        slots = timeline(NOW, count=60, price=lambda i: .1 if i in cheap else 10.)
        base = {'model': {'room_min_c': 19., 'tank_min_c': 42.}, 'morning_shortfall': 0.,
                'constraint_violation_score': 3., 'inline_kwh': 0., 'model_cost': 0.,
                'steps': [{'end': NOW + 900, 'room1': 18.5, 'room2': 19.1, 'water': 45}]}
        def replay(trial, kw):
            steps = [{**s, 'inline_kw': kw if s['inline_allowed'] and s['price'] == .1 else 0.}
                     for s in trial]
            energy = sum(s['inline_kw'] * s['dt'] for s in steps)
            cost = sum(s['inline_kw'] * s['dt'] * s['price'] for s in steps)
            return {**base, 'steps': [{**s, **base['steps'][0], 'end': s['end']} for s in steps],
                    'inline_kwh': energy, 'model_cost': cost,
                    'constraint_violation_score': max(0., 3 - energy / (kw * .25))}

        result = inline.compare_windows(slots, base, NOW, NOW, 6.5, replay, work.PlanningBudget(10))
        self.assertEqual(result['horizon_end'], NOW + 12 * 3600)
        self.assertEqual([(w['start'], w['end']) for w in result['windows']],
                         [(NOW+1800, NOW+3660), (NOW+25200, NOW+26160)])
        preferred = inline.compare_windows(slots, base, NOW+4000, NOW+4000, 6.5, replay,
                                           work.PlanningBudget(10), preferred=result)
        self.assertEqual(preferred['windows'], result['windows'][1:])

    def test_adjacent_cheap_quarters_beat_a_pricier_spaced_run(self):
        prices = {2: 2., 3: 2.2, 7: 3.}
        slots = timeline(NOW, count=16, price=lambda i: prices.get(i, 10.))
        base = {'model': {'room_min_c': 19., 'tank_min_c': 42., 'response_uncertainty_c': .10},
                'morning_shortfall': 0., 'constraint_violation_score': 1., 'inline_kwh': 0., 'model_cost': 5.,
                'steps': [{'end': NOW+900, 'room1': 18.5, 'room2': 19.1, 'water': 45}]}

        def replay(trial, kw):
            steps = [{**s, 'inline_kw': kw if s['inline_allowed'] and s['price'] < 10. else 0.}
                     for s in trial]
            energy = sum(s['inline_kw'] * s['dt'] for s in steps)
            cost = sum(s['inline_kw'] * s['dt'] * s['price'] for s in steps)
            rms = .25 - min(2., energy) * .09
            return {**base, 'steps': [{**s, 'room1': 18.5, 'room2': 19.1, 'water': 45.} for s in steps],
                    'inline_kwh': energy, 'model_cost': 5. + cost,
                    'constraint_violation_score': rms*rms*4,
                    'recovery': {'rms_deficit_c': rms, 'worst_deficit_c': .5, 'end_deficit_c': rms,
                                 'last_deficit_hours': 4., 'morning_shortfall_c': 0.}}

        result = inline.compare_windows(slots, base, NOW, NOW, 4., replay, work.PlanningBudget(10))
        self.assertEqual([(w['start'], w['end']) for w in result['windows']], [(NOW+1800, NOW+3660)])
        self.assertAlmostEqual(sum(w['estimated_cost'] for w in result['windows']), 4.2)

    def test_optional_heat_cannot_set_its_own_earlier_recovery_deadline(self):
        slots = timeline(NOW, count=56)
        base = {'model': {'room_min_c': 19., 'tank_min_c': 42.}, 'morning_shortfall': 0.,
                'constraint_violation_score': 1., 'inline_kwh': 0., 'model_cost': 78.,
                'recovery': {'rms_deficit_c': .31, 'worst_deficit_c': .55, 'end_deficit_c': 0.,
                             'last_deficit_hours': 13.5, 'morning_shortfall_c': 0.},
                'steps': [{'end': NOW+900, 'room1': 18.5, 'room2': 19.1, 'water': 49}]}
        def replay(trial, kw):
            steps = [{**s, 'room1': 18.5, 'room2': 19.1, 'water': 49.,
                      'inline_kw': 1. if s['inline_allowed'] else 0.} for s in trial]
            return {**base, 'steps': steps, 'model_cost': 81., 'constraint_violation_score': .9,
                    'inline_kwh': sum(s['inline_kw'] * s['dt'] for s in steps),
                    'recovery': {**base['recovery'], 'rms_deficit_c': .30, 'last_deficit_hours': 12.}}

        self.assertIsNone(inline.compare_windows(slots, base, NOW, NOW, 6.5, replay, work.PlanningBudget(10)))
        offered = {'windows': [{'start': NOW+1800, 'end': NOW+2760, 'kw': 6.5}], 'horizon_end': NOW+43200}
        self.assertIsNone(inline.compare_windows(slots, base, NOW, NOW, 6.5, replay,
                                                work.PlanningBudget(10), preferred=offered))

    def test_unmet_recovery_tests_a_late_cheap_quarter_on_its_own(self):
        late = NOW+3*3600
        slots = timeline(NOW, count=24, price=lambda i: 1. if i == 12 else 4.)
        base = {'model': {'room_min_c': 19., 'tank_min_c': 42.}, 'morning_shortfall': 0.,
                'constraint_violation_score': 1., 'inline_kwh': 0., 'model_cost': 10.,
                'recovery': {'rms_deficit_c': .31, 'worst_deficit_c': .55, 'end_deficit_c': .29,
                             'last_deficit_hours': 6., 'morning_shortfall_c': 0.},
                'steps': [{'end': NOW+900, 'room1': 18.5, 'room2': 19.1, 'water': 49}]}
        def replay(trial, kw):
            steps = [{**s, 'room1': 18.5, 'room2': 19.1, 'water': 49.,
                      'inline_kw': 1. if s['inline_allowed'] else 0.} for s in trial]
            return {**base, 'steps': steps, 'constraint_violation_score': .5,
                    'inline_kwh': sum(s['inline_kw'] * s['dt'] for s in steps),
                    'model_cost': 10. + sum(s['inline_kw'] * s['dt'] * s['price'] for s in steps),
                    'recovery': {**base['recovery'], 'rms_deficit_c': .20, 'end_deficit_c': 0.,
                                 'last_deficit_hours': 5.}}

        result = inline.compare_windows(slots, base, NOW, NOW, 6.5, replay, work.PlanningBudget(10))
        self.assertEqual([(w['start'], w['end']) for w in result['windows']], [(late, late+960)])


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Store.saved, Store.other = None, {}
        self.hass = Fixture()
        self.hass.time = NOW
        self.hass.states.values.clear()
        self.cap = '0.0 kw'
        self.cap_writes = []
        self.reject_cap = False
        self.clock = lambda: self.hass.time
        self.controller = runtime.Controller(self.hass, clock=self.clock, predictor=Predictor())
        self.window = {'start': NOW+1200, 'end': NOW+2160, 'kw': 6.5, 'estimated_cost': 1.23}
        self.later = {'start': NOW+4800, 'end': NOW+5760, 'kw': 6.5, 'estimated_cost': .65}
        self.plan = {'windows': [self.window, self.later], 'horizon_end': NOW+43200}
        self.publish(NOW)

        async def call(domain, service, data, blocking):
            if data['entity_id'] != inline.CAP_ENTITY:
                return await self.hass.call(domain, service, data, blocking)
            self.assertEqual((domain, service, data['entity_id']), ('select', 'select_option', inline.CAP_ENTITY))
            self.assertTrue(Store.saved['inline_restore'])
            self.assertEqual(Store.saved['last_attempt'], self.hass.time)
            self.cap_writes.append(data['option'])
            if self.reject_cap:
                raise RuntimeError('Native write failed')
            self.cap = data['option']

        self.hass.services.async_call = call
        settings = self.hass.states.async_all
        self.hass.states.async_all = lambda: settings() + [
            SimpleNamespace(entity_id=key, **vars(state)) for key, state in self.states().items()]

    def states(self):
        reported = datetime.fromtimestamp(self.hass.time, timezone.utc)
        def state(value, **attributes):
            return SimpleNamespace(state=value, attributes=attributes, last_reported=reported)
        states = {
            inline.STATUS_ENTITY: state('Blocked' if self.cap == '0.0 kw' else 'Active'),
            engine.PRIORITY: state('Heating'),
            engine.ROOM1: state('19.1'),
            engine.ROOM2: state('18.9'),
            'sensor.vp_degree_minutes_2': state('-800'),
        }
        if self.cap is not None:
            states[inline.CAP_ENTITY] = state(self.cap, options=['0.0 kw', '6.50 kw'])
        return states

    async def tick(self, at, *, allow_start=True):
        self.hass.time = at
        return await self.controller._inline_tick(self.states(), at, allow_start=allow_start)

    def publish(self, at):
        self.controller.forecast = {'inline_plan': self.plan, 'generated_at': at}

    async def test_permission_dispatches_both_planned_windows_without_approval(self):
        self.controller.data['inline_heat_allowed'] = True
        self.assertFalse(await self.tick(self.window['start'], allow_start=False))
        self.assertEqual(self.cap_writes, [])
        await self.tick(self.window['start'])
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        self.assertEqual(Store.saved['inline_used_until'], self.window['end'])
        await self.tick(self.window['end'])
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        await self.tick(self.window['end']+60)
        self.assertFalse(Store.saved['inline_restore'])
        self.publish(self.later['start']-60)
        await self.tick(self.later['start'])
        await self.tick(self.later['end'])
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw', '6.50 kw', '0.0 kw'])

    async def test_blocked_toggle_keeps_estimate_and_closes_an_external_cap(self):
        self.assertFalse(self.controller.inline_heat_allowed)
        await self.tick(self.window['start'])
        self.assertEqual(self.cap_writes, [])
        self.assertEqual(self.controller.forecast['inline_plan'], self.plan)
        self.cap = '6.50 kw'
        await self.tick(self.window['start']+60)
        self.assertEqual(self.cap_writes, ['0.0 kw'])

    async def test_turning_off_during_a_window_closes_cap_at_next_allowed_write(self):
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(self.window['start'])
        self.hass.time += 60
        await self.controller.async_enable_inline_heat(False)
        self.assertFalse(Store.saved['inline_heat_allowed'])
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        await self.tick(self.window['start']+901)
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        await self.tick(self.window['start']+902)
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])

    async def test_manual_offsets_do_not_postpone_cap_closure(self):
        start = self.window['start']
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(start)
        self.hass.states.values.update({engine.C1: '6', engine.C2: '4'})
        self.hass.time = start + 840
        await self.controller.async_enable_space_heating(False)
        self.assertEqual([data for _, _, _, data in self.hass.calls], [
            {'entity_id': engine.C1, 'value': -10}, {'entity_id': engine.C2, 'value': -10}])
        self.hass.time = start + 901
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        self.hass.time = start + 902
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        self.assertTrue(Store.saved['inline_restore'])

        # A cached zero from before the command cannot acknowledge it.
        stale = self.states()
        stale[inline.CAP_ENTITY].last_reported = datetime.fromtimestamp(start + 901, timezone.utc)
        self.hass.time += 60
        with patch.object(self, 'states', return_value=stale):
            await self.controller.async_tick()
        self.assertTrue(Store.saved['inline_restore'])
        self.hass.time += 60
        await self.controller.async_tick()
        self.assertFalse(Store.saved['inline_restore'])
        self.assertEqual(len(self.hass.calls), 2)

    async def test_missing_cap_after_restart_keeps_forecasting_and_reserves_writes(self):
        start = self.window['start']
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(start)
        await self.controller.async_stop()
        self.cap = None
        self.hass.states.values.update({engine.C1: '0', engine.C2: '0', engine.DHW: 'Economy'})
        predictor = Predictor()
        self.controller = runtime.Controller(self.hass, clock=self.clock, predictor=predictor)
        self.hass.time = start + 60
        await self.controller.async_start()
        self.hass.time = start + 1800
        await self.controller.async_tick()
        self.assertTrue(Store.saved['inline_restore'])
        self.assertFalse(self.hass.calls)
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        self.assertIn(self.hass.time, [time for time, _ in predictor.seen])
        detail = self.controller.control['inline_heat']
        self.assertTrue(detail['restore_pending'])
        self.assertFalse(detail['cap_available'])
        self.assertEqual(detail['close_not_before'], start + inline.WRITE_INTERVAL)
        self.assertIsNone(detail['zero_requested_at'])

        # HA may retain the options even while myUplink is unavailable.
        self.cap = 'unavailable'
        self.hass.time += 60
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw'])

        self.cap = '6.50 kw'
        self.hass.time += 60
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        self.assertTrue(Store.saved['inline_restore'])
        self.assertEqual(self.controller.control['inline_heat']['zero_requested_at'], self.hass.time)
        self.hass.time += 60
        await self.controller.async_tick()
        self.assertFalse(Store.saved['inline_restore'])
        self.assertFalse(self.hass.calls)
        self.hass.time += inline.WRITE_INTERVAL
        await self.controller.async_tick()
        self.assertIn({'entity_id': engine.DHW, 'option': 'Normal'},
                      [data for _, _, _, data in self.hass.calls])

    async def test_timeout_after_pump_closed_needs_a_later_live_report_across_restart(self):
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(self.window['start'])
        close = self.window['end']
        original = self.hass.services.async_call

        async def lost_response(*args, **kwargs):
            await original(*args, **kwargs)
            raise TimeoutError('No response')

        with patch.object(self.hass.services, 'async_call', lost_response), self.assertLogs(runtime._LOGGER, level='ERROR'):
            await self.tick(close)
        await self.controller.async_stop()
        self.controller = runtime.Controller(self.hass, clock=self.clock, predictor=Predictor())
        await self.controller.async_start()
        self.assertTrue(Store.saved['inline_restore'])  # same timestamp
        self.hass.time += 60
        cached = self.states()
        cached[inline.CAP_ENTITY].attributes['restored'] = True
        with patch.object(self, 'states', return_value=cached):
            await self.controller.async_tick()
        self.assertTrue(Store.saved['inline_restore'])
        self.hass.time += 60
        await self.controller.async_tick()
        self.assertFalse(Store.saved['inline_restore'])
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])

    async def test_upgrade_with_pending_cap_preserves_old_gate_through_manual_toggle_and_restart(self):
        Store.saved = {'inline_restore': True, 'last_cycle': NOW, 'last_attempt': NOW + 2}
        self.cap = '6.50 kw'
        self.hass.time = NOW + 840
        self.hass.states.values.update({engine.C1: '6', engine.C2: '4'})
        await self.controller.async_start()
        await self.controller.async_enable_space_heating(False)
        await self.controller.async_stop()
        self.controller = runtime.Controller(self.hass, clock=self.clock, predictor=Predictor())
        self.hass.time = NOW + 903
        await self.controller.async_start()
        self.assertFalse(self.cap_writes)
        self.hass.time += 1
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['0.0 kw'])
        self.assertTrue(Store.saved['inline_restore'])
        self.assertEqual(Store.saved['inline_close_not_before'], NOW + 904 + inline.WRITE_INTERVAL)

    async def test_rejected_close_keeps_its_retry_interval(self):
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(self.window['start'])
        close = self.window['end']
        self.reject_cap = True
        with self.assertLogs(runtime._LOGGER, level='ERROR'):
            await self.tick(close)
        self.assertTrue(Store.saved['inline_restore'])
        self.reject_cap = False
        await self.tick(close + 901)
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        await self.tick(close + 902)
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw', '0.0 kw'])
        self.assertTrue(Store.saved['inline_restore'])
        await self.tick(close + 962)
        self.assertFalse(Store.saved['inline_restore'])

    async def test_storage_failure_does_not_consume_a_close_that_was_never_sent(self):
        self.controller.data['inline_heat_allowed'] = True
        await self.tick(self.window['start'])
        self.controller.store.fail = True
        with self.assertRaises(OSError):
            await self.tick(self.window['end'])
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        self.controller.store.fail = False
        await self.tick(self.window['end'] + 60)
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])

    async def test_closure_due_during_forecast_is_rechecked_before_ordinary_writes(self):
        self.controller.data['inline_heat_allowed'] = True
        start = self.window['start']
        await self.tick(start)
        self.hass.time = start + 895
        self.hass.states.values[engine.DHW] = 'Economy'

        async def predict(states, now):
            self.hass.time += 20
            return {'steps': [], 'generated_at': now}

        self.controller.predictor.async_update = predict
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        self.assertEqual(Store.saved['inline_zero_requested'], start + 915)
        self.assertFalse(self.hass.calls)

    async def test_grouped_window_forecasts_without_reopening_or_closing_between_quarters(self):
        self.controller.data['inline_heat_allowed'] = True
        start = self.window['start']
        self.window['end'] = start + 3 * inline.PRICE_QUARTER + 60
        await self.tick(start)
        self.hass.time = start + 1800
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        self.assertTrue(self.controller.predictor.seen)
        self.assertGreaterEqual(self.controller.predictor.command_not_before,
                                self.window['end'] - 60 + inline.WRITE_INTERVAL)
        self.hass.time = self.window['end']
        await self.controller.async_tick()
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])

    async def test_stale_or_no_longer_needed_plan_cannot_open_cap(self):
        self.controller.data['inline_heat_allowed'] = True
        self.publish(self.window['start']-1201)
        await self.tick(self.window['start'])
        self.assertFalse(self.cap_writes)
        self.publish(self.window['start'])
        states = self.states()
        states['sensor.vp_degree_minutes_2'].state = '-20'
        await self.controller._inline_tick(states, self.window['start'])
        self.assertFalse(self.cap_writes)

    async def test_restart_closes_an_ambiguous_write_at_first_permitted_tick(self):
        self.controller.data['inline_heat_allowed'] = True
        self.reject_cap = True
        with self.assertLogs(runtime._LOGGER, level='ERROR'):
            await self.tick(self.window['start'])
        self.assertTrue(Store.saved['inline_restore'])
        self.reject_cap = False
        restored = runtime.Controller(self.hass, clock=self.clock, predictor=Predictor())
        restored.data.update(Store.saved)
        self.controller = restored
        await self.tick(self.window['start']+901)
        self.assertEqual(self.cap_writes, ['6.50 kw'])
        await self.tick(self.window['start']+902)
        await self.tick(self.window['start']+960)
        self.assertEqual(self.cap_writes, ['6.50 kw', '0.0 kw'])
        self.assertFalse(Store.saved['inline_restore'])

    async def test_migration_preserves_the_existing_switch_and_defaults_unmanaged_to_blocked(self):
        for had_phone, previous, expected in ((True, True, True), (True, False, False), (False, True, False)):
            with self.subTest(had_phone=had_phone, previous=previous):
                Store.saved = {'inline_requests_enabled': previous}
                options = {'inline_notify_service': 'mobile_app_test'} if had_phone else {}
                controller = runtime.Controller(self.hass, clock=self.clock, predictor=Predictor(options))
                await controller.async_start()
                self.assertEqual(controller.data['inline_heat_allowed'], expected)

    async def test_forecast_estimates_inline_heat_without_phone_setup(self):
        from predictive_test import BASE, SourceTests, f

        hass, states, _ = SourceTests().make()
        for key, value in ((inline.CAP_ENTITY, '0.0 kw'), (inline.STATUS_ENTITY, 'Blocked')):
            states[key] = SimpleNamespace(state=value, last_reported=datetime.fromtimestamp(BASE, timezone.utc),
                                          attributes={'options': ['0.0 kw', '6.50 kw']})
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        def plan(slots, _states, _now, model, *_args, **_kwargs):
            self.assertEqual(model['auxiliary_limit_kw'], 0)
            self.assertEqual(model['inline_room_min_c'], 18.)
            return {'horizon_end': slots[-1]['end'], 'model': model, 'morning_shortfall': 0.,
                    'steps': [{**slot, 'room1': 17.9, 'room2': 19., 'water': 49.} for slot in slots]}

        with patch.object(f, 'joint_plan', side_effect=plan), patch.object(f, 'replay_plan', side_effect=plan) as replay, \
                patch.object(f, 'compare_windows', return_value=self.plan) as compare:
            result = await predictor.async_update(states, BASE)
        compare.assert_called_once()
        self.assertTrue(replay.call_args.kwargs['assess_inline_comfort'])
        self.assertEqual(result['inline_plan'], self.plan)


if __name__=='__main__':
    unittest.main()
