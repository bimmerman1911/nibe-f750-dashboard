"""Ventilation learning, hourly comparison and myUplink dispatch."""
from datetime import datetime, timezone
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, main
from unittest.mock import patch

from integration_test import Fixture, Store, engine, runtime
from _nibe_test import ventilation as fan
from _nibe_test.predictive import DEFAULTS as DEFAULT_MODEL
from joint_scenarios_test import joint, readings, timeline, NOW, MODEL


def reading(value, now):
    return SimpleNamespace(state=str(value), attributes={}, last_reported=datetime.fromtimestamp(now, timezone.utc))


def performance(mode, recovery=.025):
    return [fan.Run(NOW - 3600 * i, mode, 0., 35., 20., fan.PRESETS[mode][1], recovery, 0., .15)
            for i in range(1, 5)]


class VentilationTests(TestCase):
    def test_preset_flows_follow_supplied_curve(self):
        self.assertEqual(fan.PRESETS, ((78, 171.9), (68, 147.8), (85, 191.8), (92, 214.3), (98, 235.6)))

    def test_history_learns_load_and_defrost_by_observed_preset(self):
        learner = fan.VentilationHistory()
        for minute in range(91):
            now = NOW + minute * 60
            defrost = minute % 30 < 5
            states = {key: reading(value, now) for key, value in {
                fan.FAN_SPEED: 85, fan.BS1: 192, fan.BT1: 0, fan.SUPPLY: 35, fan.INLET: 20,
                fan.OUTLET: -8, fan.CONDENSER: 39, fan.FREQUENCY: 0 if defrost else 70,
                fan.PRIORITY: 'Heating', fan.STATUS[0]: 'Defrosting' if defrost else 'Heating',
            }.items()}
            learner.observe(states, now)
        restored = fan.VentilationHistory()
        restored.restore(learner.dump())
        fit = fan.profile(restored.runs, 2, 0, 35, 20, now)
        self.assertEqual(fit['samples'], 3)
        self.assertAlmostEqual(fit['recovery_per_hz'], .00034 * 192 * 28 / 70)
        self.assertAlmostEqual(fit['defrost'], 1 / 6)
        self.assertIsNone(fan.profile(restored.runs, 0, 0, 35, 20, now)['recovery_per_hz'])

    def test_comparison_tests_all_five_and_requires_comfort_and_confidence(self):
        slots = [{**row, 'outdoor': 0., 'sustained_heat_kw': 2., 'capacity_source': 'fixture'}
                 for row in timeline(count=7)]
        observed = [run for i in range(4) for run in performance(i)]
        context = dict(active_mode=0, until=0., options={}, inlet=20., room=20., supply=35., outside=0.,
                       actual_max_hz=70., runs=observed, capacity_samples=[])
        budget = SimpleNamespace(remaining=lambda: 20.)
        compared = []

        def evaluate(rows, _budget):
            mode = rows[0]['ventilation_mode']
            compared.append(mode)
            self.assertEqual(rows[-1]['ventilation_mode'], 0)
            self.assertEqual(sum(row['dt'] for row in rows if row['ventilation_mode'] == mode),
                             1. if mode else 1.75)
            return dict(model=MODEL, model_cost=[10., 8., 9., 9.97, 4.][mode], inline_kwh=0.,
                        constraint_violation_score=0., morning_shortfall=0.,
                        steps=[dict(room1=20., room2=20., water=40. if mode == 1 else 47.)])

        selected, assessment, _ = fan.plan_slots(slots, context, NOW, NOW,
            {**MODEL, 'frequency_reference_hz': 84.}, 20., lambda *_: 70., evaluate, budget)
        self.assertEqual(compared, [0, 1, 2, 3, 4])
        self.assertEqual(assessment['mode'], 2)
        self.assertFalse(assessment['candidates'][4]['confident'])
        self.assertEqual(selected[0]['ventilation_mode'], 2)
        self.assertTrue(all(row['ventilation_mode'] == 0 for row in assessment['_normal_slots']))
        self.assertAlmostEqual(selected[0]['ventilation_loss_delta'], .00034 * (191.8 - 171.9))
        self.assertEqual(selected[-1]['ventilation_mode'], 0)
        def same_cost(rows, _budget):
            self.assertTrue(all(row['ventilation_mode'] == 2 for row in rows[:2]))
            return {'model': MODEL, 'model_cost': 10., 'inline_kwh': 0.,
                    'constraint_violation_score': 0., 'morning_shortfall': 0.,
                    'steps': [dict(room1=20., room2=20., water=47.)]}

        active, assessment, _ = fan.plan_slots(slots, {**context, 'active_mode': 2, 'until': NOW + 1800,
            'native_expires_at': NOW + 7200},
            NOW, NOW, {**MODEL, 'frequency_reference_hz': 84.}, 20., lambda *_: 70., same_cost, budget)
        self.assertEqual(assessment['mode'], 0)
        self.assertEqual([row['ventilation_mode'] for row in active], [2]*2+[0]*5)
        self.assertTrue(assessment['blocks'][0]['committed'])
        self.assertEqual(assessment['start'], NOW + 1800)
        self.assertEqual(assessment['native_expires_at'], NOW + 7200)
        self.assertTrue(all(row['ventilation_mode'] == 2 for row in assessment['_normal_slots']))

    def test_later_blocks_change_the_first_choice_and_keep_the_partial_tail_normal(self):
        slots = [{**row, 'outdoor': 0., 'sustained_heat_kw': 2., 'capacity_source': 'fixture'}
                 for row in timeline(count=96)]
        slots = [*slots[:-1], {**slots[-1], 'end': slots[-1]['end'] - 300, 'dt': 1/6}]
        context = dict(active_mode=0, until=0., options={}, inlet=20., room=20., supply=35., outside=0.,
                       actual_max_hz=70., capacity_samples=[],
                       runs=[run for mode in (0, 2) for run in performance(mode)])
        sequences = set()

        def evaluate(rows, _budget):
            modes = tuple(rows[i]['ventilation_mode'] for i in range(0, 92, 4))
            sequences.add(modes)
            # A higher speed in the first block only saves money when paired
            # with the other high-speed periods further into the forecast.
            cost = 20. + .3*modes[0] - sum(modes[1:])
            if all(mode == 2 for mode in modes):
                cost -= 5.
            return dict(model=MODEL, model_cost=cost, inline_kwh=0.,
                        constraint_violation_score=0., morning_shortfall=0.,
                        steps=[dict(room1=20., room2=20., water=47.)])

        selected, assessment, _ = fan.plan_slots(slots, context, NOW, NOW, {**MODEL, 'frequency_reference_hz': 84.},
            20., lambda *_: 70., evaluate, SimpleNamespace(remaining=lambda: 20.))
        self.assertTrue(all((idx,) + (0,)*22 in sequences for idx in range(5)))
        self.assertIn((2,)*23, sequences)
        self.assertEqual(assessment['mode'], 2)
        self.assertEqual(assessment['candidates'][0]['sequence'], [0]+[2]*22)
        self.assertEqual([block['mode'] for block in assessment['blocks']], [2]*23+[0])
        self.assertEqual(assessment['blocks'][-1]['end'], slots[-1]['end'])
        self.assertEqual([row['ventilation_mode'] for row in selected], [2]*92+[0]*4)
        self.assertLessEqual(len(sequences), 5 + 6*22)

    def test_joint_accounts_for_fan_electricity_even_when_coasting(self):
        rows = [{**row, 'price': 1., 'ventilation_max_hz': 64.} for row in timeline(count=8)]
        state = readings(room=20., tank=48.)
        def simulate(fan_kw):
            return joint._search([{**row, 'ventilation_fan_kw': fan_kw} for row in rows],
                                 state, NOW, MODEL, width=1, strategy='flex')
        baseline, powered = simulate(0.), simulate(.12)
        self.assertAlmostEqual(powered['model_cost'] - baseline['model_cost'], .24)
        self.assertTrue(all(step['hz'] <= 64. for step in powered['steps']))

    def test_coasting_uses_minimum_with_dhw_and_ignores_partial_hours(self):
        slots = [{**row, 'sustained_heat_kw': 2., 'capacity_source': 'fixture'} for row in timeline(count=10)]
        context = dict(active_mode=0, until=0., options={}, inlet=20., room=20., supply=35., outside=0.,
                       actual_max_hz=70., capacity_samples=[], runs=[], compare_presets=False)
        planned, assessment, minimum = fan.plan_slots(slots, context, NOW, NOW,
            {**MODEL, 'frequency_reference_hz': 84.}, 20., lambda idx, _: None if idx == 1 else 70.,
            lambda *_: self.fail('Optional comparisons require the exhaust-air reading'), SimpleNamespace())
        forecast = {'steps': [{**row, 'action': 'dhw' if idx in (1, 7) else 'off'} for idx, row in enumerate(slots)]}
        last = forecast['steps'][7]
        last['activity'] = [{'start': last['start'], 'end': last['end']-60, 'action': 'dhw'},
                            {'start': last['end']-60, 'end': last['end'], 'action': 'heat'}]
        adjusted, decision = fan.apply_coasting(planned, assessment, forecast, minimum)
        self.assertEqual(decision['mode'], 1)
        self.assertTrue(decision['coast_override'])
        self.assertEqual([row['ventilation_mode'] for row in adjusted], [1]*4+[0]*6)
        self.assertTrue(all(row['ventilation_airflow_m3h'] == 147.8 for row in adjusted[:4]))
        forecast['steps'][1]['action'] = 'off'
        self.assertTrue(fan.coasting_hour(forecast['steps'], NOW, NOW+fan.PERIOD))
        self.assertFalse(fan.coasting_hour(forecast['steps'][:3], NOW, NOW+fan.PERIOD))

    def test_review_changes_owned_preset_before_native_expiry(self):
        review, expiry = NOW + fan.PERIOD, NOW + fan.NATIVE_PERIOD
        lease = {'mode': 2, 'until': review, 'native_expires_at': expiry}
        choice = {'mode': 1, 'start': review, 'end': review + fan.PERIOD, 'committable': True}
        forecast = {'ventilation': choice}
        self.assertIsNone(fan.hourly_choice(2, review - 60, lease, forecast, True))
        self.assertEqual(fan.hourly_choice(2, review, lease, forecast, True), choice)
        self.assertIsNone(fan.hourly_choice(3, review, lease, forecast, True))
        self.assertIsNone(fan.hourly_choice(2, review, lease, forecast, False))
        self.assertEqual(fan.requested_mode(2, review, lease, choice), 1)
        self.assertEqual(fan.requested_mode(2, review, lease, {**choice, 'mode': 0}), 0)
        self.assertIsNone(fan.requested_mode(2, review, lease, {**choice, 'mode': 2}))
        self.assertEqual(fan.requested_mode(2, expiry - 900, lease, {**choice, 'mode': 2, 'end': expiry + 2700}), 2)
        self.assertIsNone(fan.requested_mode(2, expiry + 60, lease, None))
        self.assertEqual(fan.requested_mode(2, expiry + 180, lease, None), 0)
        self.assertIsNone(fan.requested_mode(3, expiry + 180, lease, None))
        self.assertEqual(fan.native_expiry({'mode': 2, 'until': expiry}, NOW), expiry)

    def test_normal_is_committed_locally_at_the_boundary(self):
        forecast = {'ventilation': {'mode': 0, 'start': NOW, 'end': NOW + fan.PERIOD, 'committable': True,
                                    'blocks': [{'mode': 0, 'start': NOW}, {'mode': 2, 'start': NOW + fan.PERIOD}]}}
        self.assertIsNone(fan.hourly_choice(0, NOW - 60, {}, forecast, True))
        self.assertIsNone(fan.hourly_choice(0, NOW, {}, forecast, False))
        self.assertEqual(fan.hourly_choice(0, NOW, {}, forecast, True)['end'], NOW + fan.PERIOD)
        self.assertIsNone(fan.requested_mode(0, NOW, {}, forecast['ventilation']))
        self.assertIsNone(fan.hourly_choice(0, NOW + fan.PERIOD, {}, forecast, True))


class DispatchTests(IsolatedAsyncioTestCase):
    async def test_sends_only_preset_datapoint_and_reserves_write_window(self):
        Store.saved, Store.other = None, {}
        hass = Fixture()
        hass.services.has_service = lambda domain, service: (domain, service) == ('myuplink', 'set_datapoint')
        hass.states.values.update({fan.FAN_SPEED: '78', 'sensor.vp_degree_minutes_2': '-120',
                                   'sensor.vp_hot_water_top_bt7': '49', 'sensor.vp_hot_water_charging_bt6': '49'})
        start = hass.time

        class Predictor:
            options = {'ventilation_enabled': True}
            async def async_update(self, _states, now):
                coast = now >= start + fan.PERIOD
                return {'status': 'Adaptive schedule', 'generated_at': now, 'model': DEFAULT_MODEL,
                        'initial_room': 20., 'initial_water': 49.,
                        'steps': [{'start': now, 'end': now + fan.PERIOD, 'action': 'dhw' if coast else 'heat', 'room': 20.,
                                   'water': 49., 'offset': -1, 'hz': 0., 'inline_kw': 0.}],
                        'ventilation': {'mode': 1 if coast else 2, 'start': now, 'end': now + fan.PERIOD,
                                        'committable': True, 'coast_override': coast}}

        controller = runtime.Controller(hass, clock=lambda: hass.time, predictor=Predictor())
        def get_entry(entity):
            self.assertEqual(entity, fan.FAN_SPEED)
            return SimpleNamespace(device_id='test-f750', platform='myuplink')

        registry = SimpleNamespace(async_get=lambda _hass: SimpleNamespace(async_get=get_entry))
        def commands(*args, **kwargs):
            writes = [(engine.C1, -1), (engine.C2, 1), (engine.DHW, 'Normal')] if hass.time >= start+fan.PERIOD else []
            return {'targets': [20, 20], 'writes': writes}
        with patch.dict(sys.modules, {'homeassistant.helpers.entity_registry': registry}), patch.object(
                runtime, 'calculate', side_effect=commands):
            await controller.async_start()
            self.assertEqual(Store.saved['ventilation_lease']['until'], start + fan.PERIOD)
            self.assertEqual(Store.saved['ventilation_lease']['native_expires_at'], hass.time + fan.NATIVE_PERIOD)
            hass.states.values[fan.FAN_SPEED] = '85'
            hass.time += 1800
            await controller.async_tick()
            self.assertEqual(len(hass.calls), 1)
            hass.time += 1800
            await controller.async_tick()
        self.assertEqual([data for _, domain, _, data in hass.calls if domain == 'myuplink'],
                         [{'device_id': 'test-f750', 'datapoint_id': 47260, 'value': mode} for mode in ('2', '1')])
        self.assertEqual([data['entity_id'] for _, domain, _, data in hass.calls if domain != 'myuplink'],
                         [engine.C1, engine.DHW])
        self.assertEqual(Store.saved['ventilation_lease']['mode'], 1)
        self.assertEqual(Store.saved['ventilation_lease']['native_expires_at'], hass.time + fan.NATIVE_PERIOD)


if __name__ == '__main__':
    main()
