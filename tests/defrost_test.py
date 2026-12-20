"""Defrost onset, held-out outcomes and compressor availability in native plans."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest

from integration_test import engine
from joint_scenarios_test import readings, timeline, NOW, MODEL
from replay_test import BASE, setup
from _nibe_test import airflow, building, defrost, joint, offset, replay, space_heat


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc)


def state(now, value, unit='', changed=None):
    return SimpleNamespace(state=str(value), last_reported=stamp(now), last_updated=stamp(now),
                           last_changed=stamp(changed if changed is not None else now-3600),
                           attributes={'unit_of_measurement': unit})


def signals(now, drop=9., outlet=-13.6, status='Heating', changed=None, fan=78.):
    return {defrost.STATUS[0]: state(now, status, changed=now if changed is None else changed),
            defrost.DROP: state(now, drop, '%'), defrost.BT21: state(now, outlet, '°C'),
            defrost.BT16: state(now, -16.3, '°C'), defrost.FREQUENCY: state(now, 0 if status == 'Defrosting' else 78),
            airflow.FAN_SPEED: state(now, fan, '%'), airflow.BS1: state(now, 159.),
            airflow.FLOW: state(now, 170., 'm³/h')}


def observe(history, minute, **kwargs):
    now = NOW + minute*60
    history.observe(signals(now, **kwargs), now)
    return history.outlook


class RiskTests(unittest.TestCase):
    def test_prefers_measured_drop_and_only_uses_real_paired_fallback(self):
        history = defrost.DefrostHistory()
        outlook = observe(history, 0)
        self.assertEqual(outlook['features']['drop_pct'], 9.)
        self.assertGreater(outlook['weight'], .6)
        self.assertLess(outlook['start'], NOW+900)
        fallback = observe(history, 1, drop='unknown')
        self.assertEqual(fallback['features']['source'], 'BS1/reference')
        self.assertAlmostEqual(fallback['features']['drop_pct'], 100*11/170)
        t = NOW+120
        states = signals(t, drop='NaN')
        states[airflow.BS1].attributes['unit_of_measurement'] = '%'
        history.observe(states, t)
        self.assertIsNone(history.outlook['features']['drop_pct'])
        self.assertFalse(history.outlook['weight'])
        self.assertIsNone(observe(history, 3, fan=68)['features']['drop_pct'])
        self.assertIsNone(observe(history, 4, fan=68, drop='unknown')['features']['drop_pct'])

    def test_warm_coil_and_old_reports_cannot_trigger(self):
        history = defrost.DefrostHistory()
        self.assertFalse(observe(history, 0, outlet=3.)['weight'])
        self.assertFalse(observe(history, 1, status='Hot water')['weight'])
        self.assertIsNone(observe(history, 2, status='unavailable'))
        states = signals(NOW)
        history.observe(states, NOW+360)
        self.assertIsNone(history.outlook)
        states = signals(NOW+420)
        states[defrost.BT16].state = '5'
        history.observe(states, NOW+420)
        self.assertFalse(history.outlook['weight'])

    def test_temperature_and_runtime_when_both_airflow_sources_missing(self):
        history = defrost.DefrostHistory()
        for minute in range(50):
            now = NOW+minute*60
            states = signals(now, drop='unknown')
            del states[airflow.BS1]
            history.observe(states, now)
            if minute == 10:
                self.assertEqual(history.outlook['weight'], 0.)
        self.assertGreater(history.outlook['weight'], 0.)
        self.assertEqual(history.outlook['features']['run_minutes'], 49.)

    def test_explicit_stop_overrides_lagging_priority_and_speed(self):
        history = defrost.DefrostHistory()
        observe(history, 0)
        states = signals(NOW+60, status='Off')
        states[engine.PRIORITY] = state(NOW+60, 'Heating')
        history.observe(states, NOW+60)
        self.assertIsNone(history.outlook)
        self.assertIsNone(history.pending)
        self.assertEqual(observe(history, 2)['features']['run_minutes'], 0.)

    def test_learns_from_misses_starts_and_duration_without_duplicate_credit(self):
        history = defrost.DefrostHistory()
        initial = observe(history, 0)
        for minute in range(1, 16):
            latest = observe(history, minute)
            observe(history, minute)
        self.assertEqual(len(history.windows), 1)
        self.assertLess(latest['probability_15m'], initial['probability_15m'])
        for minute in range(16, 20):
            observe(history, minute)
        for minute in range(20, 33):
            current = observe(history, minute, status='Defrosting', changed=NOW+20*60)
            self.assertTrue(current['active'])
            self.assertGreater(current['end'], NOW+minute*60)
        observe(history, 33)
        self.assertEqual(history.cycles[0]['seconds'], 780.)
        self.assertEqual(history.windows[1]['lead'], 300.)
        self.assertEqual(history.diagnostics()['observed_starts'], 1)
        restored = defrost.DefrostHistory()
        restored.restore(json.loads(json.dumps(history.dump())))
        restored.merge(history)
        self.assertEqual(history.dump(), restored.dump())
        self.assertEqual(history.diagnostics()['brier_score'], restored.diagnostics()['brier_score'])
        observe(restored, 40, status='Defrosting', changed=NOW+35*60)
        self.assertEqual(restored.outlook['start'], NOW+35*60)
        observe(restored, 41)
        self.assertEqual(len(restored.cycles), 1)  # partial defrost at restart

    def test_gaps_and_fan_changes_do_not_label_a_failed_warning(self):
        history = defrost.DefrostHistory()
        observe(history, 0)
        observe(history, 1, fan=68)
        observe(history, 10)
        observe(history, 11, status='Defrosting')
        observe(history, 24)
        self.assertFalse(history.windows)
        self.assertFalse(history.cycles)
        history.restore(dict(windows=[{}, {'at': -1}, 4], cycles=[None]))
        self.assertFalse(history.windows)

    def test_recorder_can_learn_without_room_or_heat_measurements(self):
        data = {}
        for minute in range(120):
            t = NOW+60*minute
            phase = minute%30
            for key, reading in signals(t, status='Defrosting' if phase >= 16 else 'Heating').items():
                data.setdefault(key, []).append(reading)
        model = building.replay(data, NOW-60, NOW+119*60, 'Europe/Stockholm')
        self.assertEqual(len(model.frost.cycles), 3)
        self.assertEqual(model.frost.diagnostics()['live_checks'], 0)
        self.assertTrue(any(r['lead'] for r in model.frost.windows))
        store = json.loads(json.dumps(model.dump()))
        restored = building.BuildingModel('Europe/Stockholm')
        restored.restore(store)
        restored.merge(model)
        self.assertEqual(len(restored.frost.cycles), 3)
        self.assertEqual(len(restored.frost.windows), len(model.frost.windows))
        self.assertEqual(observe(restored.frost, 121)['duration_minutes'], 14.)

class EventPlanningTests(unittest.TestCase):
    def test_defrost_replaces_duty_once_and_resumes_sustained_output(self):
        slot = {'defrost_minutes_per_hour': 12.}
        base = space_heat.compressor_kw(75., 35.)
        q,p,_ = space_heat.space_heating_estimate(75., 35., 2., slot, None, .5, .5)
        self.assertAlmostEqual(q, 1.25)
        self.assertAlmostEqual(p, base*.5)
        event = {'weight': 1., 'start': NOW, 'end': NOW+600, 'active': True}
        self.assertEqual(defrost.overlap(event, NOW+3600, NOW+4500), (0.,0.))
        # A ten-minute defrost ending partway through a price slot.
        states = readings(room=18.8, tank=53.)
        states.update(signals(NOW, status='Defrosting'))
        self.assertIsNone(offset.inputs(states, NOW, 4.2))
        states['sensor.vp_degree_minutes_2'].state = '-470'
        slots = timeline(count=5)
        split = [{**slots[0], 'end': NOW+300, 'price': 9.},
                 {**slots[0], 'start': NOW+300}, *slots[1:]]
        plan = joint._search(split, states, NOW, {**MODEL, 'defrost': event},
                             command_not_before=NOW+420, width=1, strategy='capacity')
        first = plan['steps'][0]
        self.assertAlmostEqual(first['defrost_minutes'], 5.)
        self.assertEqual(first['space_heat_kwh'], 0.)
        self.assertEqual(first['compressor_kw'], 0.)
        self.assertEqual(first['hz'], 0.)
        self.assertNotEqual(first['degree_minutes'], -470.)
        self.assertAlmostEqual(sum(s.get('defrost_minutes',0) for s in plan['steps']), 10.)
        self.assertGreater(plan['steps'][1]['space_heat_kwh'], 0.)
        self.assertEqual(plan['inline_kwh'], 0.)
        self.assertAlmostEqual(plan['model_cost'], sum(s['compressor_kw']*s['dt']*s['price'] for s in plan['steps']))

    def test_ending_the_run_before_the_forecast_cancels_the_event(self):
        event = {'weight': .8, 'start': NOW+420, 'end': NOW+1020, 'active': False}
        states = readings(room=20., tank=53.)
        states[building.DM].state = '15'
        states[engine.C1].state = '-10'
        states[engine.REQUIRED].state = '19'
        plan = joint._search(timeline(count=6), states, NOW, {**MODEL, 'defrost': event},
                             command_not_before=NOW+900, width=1, strategy='flex')
        self.assertFalse(any(s.get('defrost_minutes') for s in plan['steps']))
        self.assertFalse(any(s.get('clear_share') for r in plan['_command_slices'] for s in r))


class ForecastTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_warning_releases_estimated_downtime_after_refresh_guard(self):
        _, states, predictor = setup([2., .5], room=18.8)
        states.update(signals(BASE))
        plan = await predictor.async_update(states, BASE)
        self.assertTrue(plan['model']['defrost']['weight'])
        states.update(signals(BASE+60, drop=1.))
        self.assertIs(await predictor.async_update(states, BASE+60), plan)
        states.update(signals(BASE+120, drop=1.))
        renewed = await predictor.async_update(states, BASE+120)
        self.assertEqual(renewed['generated_at'], BASE+120)
        self.assertFalse(renewed['model']['defrost']['weight'])
        self.assertFalse(any(s.get('defrost_minutes') for s in renewed['steps']))

    async def test_real_plan_replay_and_defrost_edges_override_cache_but_keep_gate(self):
        _, states, predictor = setup([2.,.5], room=18.8)
        predictor.command_not_before = BASE+720
        states.update(signals(BASE))
        plan = await predictor.async_update(states, BASE)
        self.assertIn('plan_id', plan, plan.get('message'))
        self.assertTrue(plan['model']['defrost']['weight'])
        self.assertTrue(replay.replay(predictor.replay_entry)['matches'])
        self.assertGreater(sum(s.get('defrost_minutes',0.) for s in plan['steps']), 0.)
        states.update(signals(BASE+60, status='Defrosting'))
        during = await predictor.async_update(states, BASE+60)
        self.assertEqual(during['status'], 'Adaptive schedule', during['message'])
        self.assertTrue(during['model']['defrost']['active'])
        self.assertTrue(during['commands'][0]['locked'])
        self.assertEqual(during['commands'][0]['end'], BASE+720)
        self.assertTrue(replay.replay(predictor.replay_entry)['matches'])
        states.update(signals(BASE+360, outlet=8., drop=0.))
        after = await predictor.async_update(states, BASE+360)
        self.assertEqual(after['generated_at'], BASE+360)
        self.assertFalse(after['model']['defrost']['active'])
        self.assertFalse(after['model']['defrost']['weight'])

    async def test_hot_water_only_retains_draw_and_defers_compressor_output(self):
        _, states, predictor = setup([1.,1.])
        predictor.space_heating_enabled = False
        for key in ('sensor.vp_hot_water_top_bt7', 'sensor.vp_hot_water_charging_bt6'):
            states[key].state = '40'
        states[engine.DHW].state = 'Normal'
        states.update(signals(BASE,status='Defrosting'))
        plan = await predictor.async_update(states, BASE)
        self.assertEqual(plan['planner'], 'dhw')
        first, second = plan['steps'][:2]
        self.assertAlmostEqual(first['defrost_minutes'], 10.5)
        self.assertLess(first['compressor_kw'], second['compressor_kw'])
        self.assertLess(first['water'], second['water'])
        self.assertTrue(all(c['offset'] == -10. for c in plan['commands']))


if __name__ == '__main__':
    unittest.main()
