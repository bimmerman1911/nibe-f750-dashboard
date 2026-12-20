"""Regression cases for point-in-time selection and independent offline audits."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from integration_test import Fixture, Store, engine, load, runtime
import predictive_test as fixtures
from _nibe_test import evidence, replay
from _nibe_test.space_heat import Table, HZ_GRID, BT12_GRID

f = fixtures.f
BASE = datetime.fromisoformat('2027-01-15T01:00:00+01:00').timestamp()
ROOT = Path(__file__).resolve().parents[1]


def setup(prices, *, outdoor=0., room=19.8, running=True):
    hass, states, _ = fixtures.SourceTests().make()
    for state in states.values():
        state.last_reported = datetime.fromtimestamp(BASE - 40, timezone.utc)
    states[engine.ROOM1].state = states[engine.ROOM2].state = str(room)
    states['sensor.vp_current_outd_temp_bt1'].state = str(outdoor)
    states['sensor.vp_current_compressor_frequency'].state = '62' if running else '0'
    states['sensor.vp_degree_minutes_2'].state = '-430' if running else '8'
    states[engine.PRIORITY].state = 'Heating' if running else 'Off'
    states[engine.PRICE].attributes['raw_today'] = [
        {'start': fixtures.iso(BASE + i*3600), 'end': fixtures.iso(BASE + (i+1)*3600), 'value': price}
        for i, price in enumerate(prices)]
    states[engine.PRICE].attributes['ignored_private_attribute'] = 'excluded-data'
    states['sensor.unrelated'] = SimpleNamespace(state='excluded-data', entity_id='sensor.unrelated',
        attributes={}, last_reported=states[engine.C1].last_reported)

    async def weather(*args, **kwargs):
        return {'weather.home': {'forecast': [
            {'datetime': fixtures.iso(BASE + i * 3600), 'temperature': outdoor}
            for i in range(-1, 26)]}}
    hass.services.async_call = weather
    predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'room_min_c': 19.,
                                   'heat_loss_kw_per_k': .082, 'private': 'excluded-data'})
    return hass, states, predictor


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_search_repeats_commands_reasons_and_scores_for_three_price_and_load_cases(self):
        for label, prices, outdoor, room, running in (
            ('cheap night before peak', [.2, .2, .3, .4, 5., 5., 4.], 2., 19.5, True),
            ('flat cycling', [1.] * 8, 3., 19.3, False),
            ('prolonged cold', [1.] * 10, -15., 18.7, True)):
            with self.subTest(case=label):
                _, states, predictor = setup(prices, outdoor=outdoor, room=room, running=running)
                predictor.command_not_before = BASE + 300
                live = await predictor.async_update(states, BASE)
                self.assertIn('plan_id', live, live['message'])
                self.assertNotIn('payload', json.dumps(live))
                entry = json.loads(json.dumps(predictor.replay_entry))
                frozen = evidence.unpack(entry)
                self.assertNotIn('excluded-data', json.dumps(frozen))
                self.assertEqual(frozen['inputs'][engine.C1]['age_s'], 40)
                self.assertEqual(frozen['prices'][0]['price'], prices[0])
                self.assertEqual(frozen['weather'][0][1], outdoor)
                self.assertTrue(frozen['candidates'])
                self.assertIn('selection_key', frozen['candidates'][0])
                with patch.object(replay.joint, 'dispatch', side_effect=AssertionError('live solver')):
                    audit = replay.replay(entry)
                self.assertTrue(audit['matches'])
                self.assertEqual(audit['first_interval'], live['commands'][0])
                self.assertEqual(audit['first_writable'], live['commands'][1])
                self.assertEqual(audit['reason'], live['message'])
                self.assertEqual(audit['score'], live['selection_score'])
                self.assertEqual(audit['expanded'], live['planning']['total_expanded'])
                if label == 'flat cycling':
                    self.assertTrue({'heat', 'off'} <= {c['action'] for c in live['commands']})
                self.assertEqual([row['name'] for row in audit['comparisons']], ['steady','immediate','delayed'])
                for row in audit['comparisons']:
                    if row['first_constraint']:
                        self.assertIsNone(row['cost_difference_sek'])
                    else:
                        self.assertAlmostEqual(row['cost_difference_sek'], row['cost_sek'] - live['model_cost'])
                if label == 'prolonged cold':
                    self.assertIsNotNone(audit['comparisons'][-1]['first_constraint'])

    async def test_a_later_publication_cannot_enter_earlier_replay(self):
        _, states, predictor = setup([.4, .9, 3.])
        attrs = states[engine.PRICE].attributes
        attrs['raw_tomorrow'] = [{'start': fixtures.iso(BASE+10800), 'end': fixtures.iso(BASE+14400), 'value': 97.}]
        before = await predictor.async_update(states, BASE)
        previous = predictor.replay_entry
        self.assertEqual(len(evidence.unpack(previous)['prices']), 3)
        self.assertIs(await predictor.async_update(states, BASE+60), before)
        self.assertIs(previous, predictor.replay_entry)
        attrs['tomorrow_valid'] = True
        attrs['raw_today'][0]['value'] = 7.
        after = await predictor.async_update(states, BASE+901)
        self.assertNotEqual(before['plan_id'], after['plan_id'])
        old = evidence.unpack(previous)
        new = evidence.unpack(predictor.replay_entry)
        self.assertEqual([p['price'] for p in old['prices']], [.4, .9, 3.])
        self.assertEqual([p['price'] for p in new['prices']], [7., .9, 3., 97.])
        self.assertEqual(new['incumbent']['commands'], before['commands'])
        self.assertTrue(replay.replay(previous)['matches'])
        self.assertTrue(replay.replay(predictor.replay_entry)['matches'])

    async def test_reduced_work_and_a_final_fan_change_use_frozen_trajectory_and_cop(self):
        _, states, predictor = setup([1., 2., 3.])
        predictor.ventilation = {'runs': [], 'active_mode': 0, 'until': 0., 'options': {}}
        class Limited(f.PlanningBudget):
            def remaining(self):
                return 2.4
        def presets(slots, context, now, earliest, model, *_):
            cells = tuple(tuple((.4, .008, .35) for _ in BT12_GRID) for _ in HZ_GRID)
            model.update(_space_heat_flow=171.9, _space_heat_tables={171.9: Table(cells, ())})
            return slots, {'mode': 0}, slots
        def adjust(slots, decision, result, minimum, *, first_only):
            return (slots if first_only else [{**s, 'ventilation_fan_kw': .06} for s in slots]), decision
        with patch.object(f, 'PlanningBudget', Limited), patch.object(f, 'ventilation_slots', presets), \
                patch.object(f, 'apply_coasting', adjust):
            plan = await predictor.async_update(states, BASE)
        self.assertTrue(plan['commands'])
        snapshot = evidence.unpack(predictor.replay_entry)
        self.assertTrue(snapshot['work']['search_limited'])
        self.assertEqual(len(snapshot['stages']), 2)
        self.assertTrue(snapshot['tables'])
        result = replay.replay(predictor.replay_entry)
        self.assertTrue(result['matches'])
        self.assertTrue(result['budget_limited'])
        self.assertEqual(result['fan_replay_expansions'], snapshot['work']['fan_replay_expansions'])

    async def test_dhw_only_and_cli_use_no_ha_or_solver_dependencies(self):
        _, states, predictor = setup([.3, 2.])
        predictor.space_heating_enabled = False
        plan = await predictor.async_update(states, BASE)
        entry = predictor.replay_entry
        self.assertEqual(entry['planner'], 'dhw')
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'diagnostics.json'
            file.write_text(json.dumps({'data': {'decision_replays': {'plans': [entry]}}}))
            command = [sys.executable, '-IBS', str(ROOT/'scripts/replay_plan.py'), str(file)]
            self.assertIn(plan['plan_id'], subprocess.check_output(command + ['--list'], text=True))
            result = json.loads(subprocess.check_output(command + ['--plan', plan['plan_id']], text=True))
            self.assertTrue(result['matches'])
            self.assertEqual(result['comparisons'], [])
        with self.assertRaises(ValueError):
            evidence.unpack({**entry, 'plan_id': 'bad'})

    async def test_failure_to_pack_data_cannot_stop_live_planning(self):
        _, states, predictor = setup([1., 2.])
        with patch.object(f, 'record', side_effect=ValueError('bad data')), self.assertLogs(f._LOGGER, 'ERROR'):
            live = await predictor.async_update(states, BASE)
        self.assertTrue(live['commands'])
        self.assertIsNone(predictor.replay_entry)


class ArchiveTests(unittest.TestCase):
    def test_duplicates_eviction_restart_and_byte_cap(self):
        history = evidence.History()
        with patch.object(evidence, 'MAX_PLANS', 3), patch.object(evidence, 'MAX_ENCODED', 24):
            for i in range(5):
                entry = {'plan_id': str(i), 'payload': 'x' * 8}
                self.assertTrue(history.add(entry))
                self.assertFalse(history.add(deepcopy(entry)))
            self.assertEqual(list(history.plans), ['2','3','4'])
            self.assertTrue(history.add({'plan_id': '5', 'payload': 'x' * 14}))
            self.assertEqual(list(history.plans), ['4', '5'])
            self.assertFalse(history.add({'plan_id': '6', 'payload': 'x' * 25}))
            restored = evidence.History()
            restored.restore(deepcopy(history.dump()))
            self.assertEqual(history.dump(), restored.dump())

    def test_closed_budget_refuses_extra_or_missing_work(self):
        trace = replay.RecordedBudget({'checks': [[True, 1]], 'proposals': []})
        with self.assertRaises(ValueError):
            trace.verify()
        trace = replay.RecordedBudget({'checks': [], 'proposals': []})
        with self.assertRaises(ValueError):
            trace.checkpoint(True)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_archive_links_write_gate_and_later_reports_without_replanning(self):
        source, states, predictor = setup([.5, .5, 2.])
        Store.other = {}
        Store.saved = {'last_attempt': BASE - 600, 'last_cycle': BASE - 600}
        hass = Fixture()
        hass.time = BASE
        hass.states = SimpleNamespace(async_all=lambda: list(states.values()))
        hass.async_add_executor_job = source.async_add_executor_job
        predictor.hass = source
        controller = runtime.Controller(hass, clock=lambda:hass.time, predictor=predictor)
        controller.offset_learner.air_limit.sustained = {'time':BASE-600, 'hz':84., 'flow':160., 'tin':20.}
        await controller.async_start()
        key = controller.forecast['plan_id']
        self.assertFalse(hass.calls)
        self.assertEqual(controller.prediction_log[-1]['plan_id'], key)
        self.assertEqual(controller.room_checks.records[-1]['plan_id'], key)
        self.assertIn('1', Store.other['nibe_f750.predictions']['room_checks'][-1]['targets'])
        self.assertEqual(len(Store.other['nibe_f750.replays']['plans']), 1)
        self.assertNotIn('payload', json.dumps(controller.forecast))
        initial = evidence.unpack(predictor.replay_entry)
        self.assertEqual(initial['locks']['last_attempt'], BASE-600)
        hass.time += 60
        await controller.async_tick()
        self.assertEqual(len(controller.replays.plans), 1)
        # Repeated values with an old report time cannot confirm a write.
        self.assertFalse(controller.prediction_log[-1]['outcomes']['reports'])
        hass.time += 300
        await controller.async_tick()
        self.assertTrue(hass.calls)
        self.assertEqual(controller.decision_log[-1]['plan_id'], key)
        hass.time += 60
        states[engine.C1].last_reported = datetime.fromtimestamp(hass.time, timezone.utc)
        states[engine.C1].state = '4'
        await controller.async_tick()
        hass.data = {runtime.DOMAIN: {'test': controller}}
        diagnostics = load('diagnostics')
        result = await diagnostics.async_get_config_entry_diagnostics(hass, SimpleNamespace(entry_id='test'))
        self.assertIn('indoor_forecast_validation', result)
        self.assertEqual(result['indoor_forecast_checks'][-1]['plan_id'], key)
        exported = json.loads(json.dumps(result['decision_replays']))
        events = exported['outcomes'][key]
        self.assertEqual(events['decisions'][0]['decision']['blocked'], 'Locked command interval')
        self.assertTrue(any(event['decision']['attempts'] for event in events['decisions']))
        self.assertEqual(events['reports'][-1]['values'][engine.C1][0], '4')
        self.assertEqual(evidence.unpack(exported['plans'][0])['inputs'][engine.C1]['value'], '0')
        self.assertTrue(replay.replay(exported['plans'][0])['matches'])
        await controller.async_stop()


if __name__ == '__main__':
    unittest.main()
