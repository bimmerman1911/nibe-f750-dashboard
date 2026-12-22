"""Both heating policies must describe one physical pump."""
from datetime import datetime, timezone
import json
from math import expm1
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from integration_test import engine
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline
import predictive_test as fixtures
from predictive_test import BASE, f, rows
from _nibe_test import accounting, defrost, evidence, pump_validation, replay
from _nibe_test.native_curve import fit_curve
from _nibe_test.native_supply import ADDITIONAL_START, calibrate_plant
from _nibe_test.offset import DM, OffsetLearner
from _nibe_test.plan_costs import DailyReference, day_bounds, restore_readings
from _nibe_test.predictive import DEFAULTS


def history(now):
    samples = [(now - 3600, outside, offset, 34. - .6 * outside + 1.5 * offset, None)
               for outside in (-5., -2., 1., 5.) for offset in (-4., 0., 4.)]
    windows = []
    for hz in (30, 40, 50, 60, 65, 70, 75, 80, 0, 0, 0, 0, 0):
        rise = (hz * .2 - 11.) * -expm1(-1. / 6. / (1.5 if hz else 2.5))
        windows.append((now - 600., 1. / 6., 20., 31., 31. + rise, hz))
    return {'curve': samples, 'supply_windows': windows}


def additional(states, now):
    states[ADDITIONAL_START] = SimpleNamespace(
        state='480', attributes={}, last_reported=datetime.fromtimestamp(now, timezone.utc))


class SharedPlantTests(unittest.TestCase):
    def test_equal_settings_have_identical_physics_in_both_weather_directions(self):
        for final, tank, cap in [(-8., 52., 0.), (8., 52., 0.), (-8., 39., 6.5)]:
            with self.subTest(final=final, tank=tank):
                states = readings(room=19.8, tank=tank)
                additional(states, NOW)
                states[DM].state = '-600'
                model = {**DEFAULTS, **MODEL, 'auxiliary_limit_kw': cap,
                         'temporary_heat': ((.5, .15), (0., 0.)),
                         'building_heat_loss': {'stored_heat_kw': 1.45}}
                response = {'start_dm': -80., 'aux_dm': -900., 'theta': [.35, .25, .75, .1]}
                curve = calibrate_plant(states, NOW, model, response, history(NOW), 0.)
                self.assertAlmostEqual(curve.slope, .6)
                self.assertAlmostEqual(curve.offset_gain, 1.5)
                self.assertEqual(response['aux_dm'], -560.)
                self.assertEqual(response['supply_response']['heating_hours'], 1.5)
                self.assertEqual(response['supply_response']['cooling_hours'], 2.5)
                slots = timeline(count=24, price=lambda i: 2.)
                for i, row in enumerate(slots):
                    row['outdoor'] = final * i / 23
                normal = joint.native_curve_plan(slots, states, NOW, model, response, 20., 84., curve, None, None)
                smart = joint._search(slots, states, NOW, model, response, strategy='previous',
                                      incumbent={'commands': normal['commands']}, width=1)
                self.assertEqual(normal['planning']['initial_state']['stored_heat_kw'], 1.45)
                self.assertTrue(all(c['offset'] == 0 and c['dhw_mode'] == 'Normal' for c in smart['commands']))
                # The policies give different reasons for the same DHW setting.
                for a, b in zip(normal['steps'], smart['steps'], strict=True):
                    self.assertEqual(a, {**b, 'dhw_reason': a['dhw_reason']})
                self.assertEqual(normal['heat_balance'], smart['heat_balance'])
                self.assertEqual(normal['terminal_state'], smart['terminal_state'])
                self.assertEqual(normal['model_cost'], smart['model_cost'])
                self.assertAlmostEqual(smart['steps'][-1]['required_supply'], 34. - .6 * final)
                if cap:
                    self.assertTrue(any(s['action'] == 'dhw' for s in smart['steps']))

    def test_sparse_gain_data_does_not_invent_a_supply_stop(self):
        anchor = (NOW, -2.5, -6., 26.3, None)
        old = (NOW-900., -2.5, 4., 41.9, None)
        for samples in ([old, anchor], [old, old, anchor, anchor]):
            curve = fit_curve(samples, anchor)
            self.assertAlmostEqual(curve.target(-2.5, -6.), 26.3)
        self.assertAlmostEqual(curve.offset_gain, 1.56)

    def test_native_addition_obeys_the_same_threshold_and_limit(self):
        states = readings(room=19.5, tank=52.)
        states[DM].state = '-600'
        states[engine.C1].state = '5'
        states[engine.REQUIRED].state = '41.5'
        additional(states, NOW)
        model = {**DEFAULTS, **MODEL, 'auxiliary_limit_kw': 6.5}
        response = {'theta': [1., .5, .5, 0.], 'aux_dm': -900., 'start_dm': -80.}
        curve = calibrate_plant(states, NOW, model, response, history(NOW), 5.)
        slots = timeline(count=2)
        default = joint.native_curve_plan(slots, states, NOW, model, response, 20., 84., curve, None, None)
        smart = joint._search(slots, states, NOW, model, response, strategy='previous', incumbent=default)
        self.assertGreater(default['inline_kwh'], 0.)
        self.assertEqual(default['inline_kwh'], smart['inline_kwh'])
        self.assertEqual(default['model_cost'], smart['model_cost'])
        states[ADDITIONAL_START].state = 'unavailable'
        fallback = {'aux_dm': -900.}
        calibrate_plant(states, NOW, model, fallback, history(NOW), 5.)
        self.assertEqual(fallback['aux_dm'], -900.)

    def test_ceiling_requires_new_reports_and_is_invalidated_by_a_higher_reading(self):
        fit = OffsetLearner()
        def off(at, dm=100.):
            states = readings(now=at, mode='Off', q=0.)
            states[DM].state = str(dm)
            states[engine.REQUIRED].state = '20'
            return states
        stale = off(NOW)
        for minute in range(7):
            fit.update(stale, NOW + minute*60, 4.2)
        self.assertIsNone(fit.dm_ceiling)
        for minute in range(7, 13):
            at = NOW + minute*60
            fit.update(off(at), at, 4.2)
        other = OffsetLearner()
        self.assertTrue(other.restore(json.loads(json.dumps(fit.dump()))))
        self.assertEqual(other.dm_ceiling, 100.)
        at += 60
        other.update(off(at, 112.), at, 4.2)
        self.assertIsNone(other.dm_ceiling)

    def test_midnight_heat_and_temporary_disturbances_survive_restart(self):
        zone = ZoneInfo('Europe/Stockholm')
        start, _ = day_bounds(NOW, zone)
        daily = DailyReference()
        daily.observe(readings(now=start-45), start-45, zone, stored_heat_kw=0.)
        daily.observe(readings(now=start+15), start+15, zone, stored_heat_kw=2.)
        warmth = ((1., .5), (0., 0.))
        daily.observe(readings(now=NOW), NOW, zone, stored_heat_kw=3., temporary_heat=warmth)
        daily.observe(readings(now=NOW+600), NOW+600, zone, stored_heat_kw=4.)
        restored = DailyReference()
        restored.restore(json.loads(json.dumps(daily.dump())))
        data = restored.snapshot()
        self.assertEqual((data['time'], data['stored_heat_kw']), (start, 0.))
        self.assertEqual([at for at, _ in data['warmth']], [NOW, NOW+600])
        self.assertEqual(data['warmth'][-1][1][0][0], 0.)

    def test_only_fresh_later_reports_for_the_simulated_settings_are_scored(self):
        p = joint._search(timeline(count=2), readings(), NOW, MODEL, command_not_before=NOW+960)
        check = pump_validation.prediction(p)
        self.assertEqual(check['at'], NOW+900)
        def record():
            return {'generated_at': NOW, 'outcomes': {'pump_response': dict(check)}}
        good, stale, changed = record(), record(), record()
        for minute in range(1, 16):
            at = NOW + minute * 60
            states = readings(now=at)
            pump_validation.observe([good], states, at)
            states[DM].last_reported = datetime.fromtimestamp(NOW, timezone.utc)
            pump_validation.observe([stale], states, at)
            states[engine.C1].state = '8'
            pump_validation.observe([changed], states, at)
        pump_validation.observe([stale], readings(now=NOW+1200), NOW+1200)
        audit = pump_validation.summary([good, good, stale, changed])
        self.assertEqual(audit['checks']['missing reports'], 1)
        self.assertEqual(audit['checks']['different controls or inline heat'], 1)
        for key, value in (('degree_minutes', -120.), ('supply', 36.), ('hz', 42.)):
            self.assertEqual(audit[key]['reports'], 1)
            self.assertAlmostEqual(audit[key]['mae'], abs(check['predicted'][key]-value))


class ForecastTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_cost_survives_defrost_at_midnight_and_restart(self):
        hass, states, _ = fixtures.SourceTests().make()
        bill = accounting.Accounting()
        start, end = day_bounds(BASE, bill.zone)
        now = end - 3600.
        for state in states.values():
            state.last_reported = datetime.fromtimestamp(now, timezone.utc)
        states[engine.PRICE].attributes['raw_today'] = [
            {'start': fixtures.iso(t), 'end': fixtures.iso(t + 3600), 'value': 2.}
            for t in range(int(start), int(end), 3600)]
        # A previous installation saved the status but not its transition time.
        initial = readings(start)
        initial[DM].state = '-624'
        initial[defrost.FREQUENCY].state = '1'
        initial[defrost.STATUS[0]] = SimpleNamespace(state='Defrosting', attributes={},
            last_reported=datetime.fromtimestamp(start, timezone.utc))
        bill.daily_reference.observe(initial, start, bill.zone)
        bill.observation_day = datetime.fromtimestamp(start, bill.zone).date().isoformat()
        bill.observations = [(start, now, .8, 2., False, 0., 2.5, 0., 78.)]
        restored = accounting.Accounting()
        restored.restore(json.loads(json.dumps(bill.dump())))
        cycles = [{'at': start - 480., 'seconds': 585.}, {'at': start + 3600., 'seconds': 600.}]
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.day_reference = restored.daily_reference.snapshot(defrost_cycles=cycles)
        predictor.day_reference['outdoor'] = [(t, 0.) for t in range(int(start + 900), int(now), 900)]
        # A different live defrost belongs to Smart Control only.
        states[defrost.STATUS[0]] = SimpleNamespace(state='Defrosting', attributes={},
            last_reported=datetime.fromtimestamp(now, timezone.utc))
        states[defrost.FREQUENCY].state = '0'
        plan = await predictor.async_update(states, now)
        self.assertEqual(plan['status'], 'Adaptive schedule', plan.get('message'))
        self.assertEqual(plan['model']['defrost']['start'], now)
        ref = plan['daily_default_cost']
        self.assertEqual(ref['seconds'], end - start)
        self.assertEqual(ref['initial_defrost']['end'], start + 105.)
        cost = restored.daily_cost(now, plan, True, False)
        self.assertIsNone(cost['comparison_reason'])
        self.assertGreater(cost['default_sek'], 0.)
        self.assertEqual(cost['comparison']['basis'], 'matched heat')
        self.assertEqual(cost['smart_sek'], cost['recorded_sek'] + cost['projected_sek'])

    def test_defrost_duration_fallback_uses_only_the_starting_status(self):
        zone = ZoneInfo('Europe/Stockholm')
        start, _ = day_bounds(BASE, zone)
        for elapsed in (None, 480.):
            initial = readings(start)
            initial[defrost.STATUS[1]] = SimpleNamespace(state='Avfrostning', attributes={},
                last_reported=datetime.fromtimestamp(start, timezone.utc),
                last_changed=datetime.fromtimestamp(start - elapsed, timezone.utc) if elapsed else None)
            saved = DailyReference()
            saved.observe(initial, start, zone)
            states = restore_readings(json.loads(json.dumps(saved.anchor['readings'])))
            event = defrost.initial_defrost(states, start, [{'at': start+3600, 'seconds': 600.}])
            self.assertEqual(event['source'], 'Estimated duration')
            self.assertEqual(event['end'], start + 630. - (elapsed or 0.))
            self.assertTrue(event['active'])
        self.assertIsNone(defrost.initial_defrost(readings(start), start, [
            {'at': start - 300., 'seconds': 300.}, {'at': start + 1., 'seconds': 600.}]))

    async def test_daily_cost_never_backdates_current_heat_to_day_start(self):
        hass, states, _ = fixtures.SourceTests().make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        start = BASE - 900
        states[engine.PRICE].attributes['raw_today'].insert(0, {
            'start': fixtures.iso(start), 'end': fixtures.iso(BASE), 'value': 1.})
        daily = DailyReference()
        daily.observe(readings(now=start, room=19.5), start, ZoneInfo('Europe/Stockholm'), stored_heat_kw=0.)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.day_reference = daily.snapshot()
        profile = ((1., .5), (0., 0.))
        predictor.adaptive_model = {'building_heat_loss': {'stored_heat_kw': 2.4}, 'temporary_heat': profile}
        with patch.object(f, 'native_curve_plan', wraps=f.native_curve_plan) as default:
            plan = await predictor.async_update(states, BASE)
        self.assertEqual(plan['daily_default_cost']['initial_stored_heat_kw'], 0.)
        self.assertEqual(plan['planning']['initial_state']['stored_heat_kw'], 2.4)
        reference = default.call_args.args[3]
        self.assertEqual(reference['temporary_heat'][0][0], 0.)
        self.assertEqual(reference['_warmth_history'], [(BASE, profile)])

    async def test_real_forecast_calibrates_once_and_records_the_same_response_for_replay(self):
        hass, states, _ = fixtures.SourceTests().make()
        additional(states, BASE)
        states[engine.PRICE].attributes['raw_today'] = rows(hours=3)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'default_curve_offset': -2.})
        predictor.adaptive_model = {'initial_heat_kw': 2., 'building_heat_loss': {'stored_heat_kw': .87},
                                    'temporary_heat': ((.35, .12), (0., 0.))}
        daily = DailyReference()
        daily.observe(states, BASE, ZoneInfo('Europe/Stockholm'))
        predictor.day_reference = {**daily.snapshot(), **history(BASE)}
        with patch.object(f, 'calibrate_plant', wraps=f.calibrate_plant) as fit:
            plan = await predictor.async_update(states, BASE)
        fit.assert_called_once()
        self.assertEqual(plan['status'], 'Adaptive schedule', plan['message'])
        default = plan['daily_default_cost']
        self.assertEqual(default['initial_stored_heat_kw'], .87)
        self.assertEqual(default['curve']['offset'], -2.)
        frozen = evidence.unpack(predictor.replay_entry)
        for key in ('curve', 'supply_response', 'aux_dm', 'start_dm'):
            self.assertEqual(default[key], plan['offset_response'][key])
            self.assertEqual(frozen['response'][key], default[key])
        self.assertTrue(replay.replay(predictor.replay_entry)['matches'])


if __name__ == '__main__':
    unittest.main()
