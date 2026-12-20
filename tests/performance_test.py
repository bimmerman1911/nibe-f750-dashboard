"""Operating evidence shared by airflow, building, COP and fan planning."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest

from integration_test import engine
from _nibe_test import air_limit, airflow, building, cop_map, space_heat, ventilation

NOW = 1800000000


def sensors(now, mode=1, hz=70., reported=100., iced=False, outlet=-10.):
    percent, flow = airflow.PRESETS[mode]
    stamp = datetime.fromtimestamp(now, timezone.utc)
    def value(v, unit=''):
        return SimpleNamespace(state=str(v), last_reported=stamp, last_updated=stamp,
                               attributes={'unit_of_measurement': unit})
    return {
        engine.ROOM1: value(20), engine.ROOM2: value(19), engine.PRIORITY: value('Heating'),
        engine.SUPPLY: value(35), engine.REQUIRED: value(40), building.DM: value(-400),
        building.INLINE: value(0), building.MAXIMUM: value(reported), building.BT1: value(-2),
        building.FREQUENCY: value(0 if iced else hz), building.EVAPORATOR: value(-16.5, '°C'),
        building.INLET: value(20, '°C'), building.OUTLET: value(outlet, '°C'),
        building.CONDENSER: value(35, '°C'), building.STATUS[0]: value('Defrosting' if iced else 'Heating'),
        airflow.FAN_SPEED: value(percent, '%'), airflow.BS1: value(flow if not iced else 80., 'm³/h'),
        airflow.FLOW: value('unknown', 'm³/h')}


def forecast_slots(runs, mode=1, samples=(), cap=70.):
    context = dict(active_mode=1, options={}, inlet=20., room=20., supply=35.,
                   outside=-2., actual_max_hz=70., capacity_samples=samples)
    source = [dict(outdoor=-2., sustained_heat_kw=2.3, capacity_source='Prior')]
    rows, fits = ventilation.preset_performance(source, context, {'frequency_reference_hz': 100.},
                                               NOW + 14400, 20., mode, cap, runs)
    return rows[0], fits[0]


class PerformanceTests(unittest.TestCase):
    def test_change_never_borrows_a_previous_presets_airflow(self):
        limit = air_limit.AirLimit()
        limit.update(sensors(NOW, mode=4), NOW)
        t = NOW + 60
        states = sensors(t)
        volume = states[airflow.BS1]
        volume.attributes['unit_of_measurement'] = 'l/s'
        volume.state = str(147.8 / 3.6)
        actual = building.reading(states, t, air_limit=limit)
        self.assertAlmostEqual(actual.flow, 147.8)
        self.assertAlmostEqual(actual.heat, 2.47, delta=.01)
        self.assertEqual(actual.mode, 1)
        self.assertAlmostEqual(air_limit.sample(states, t)['flow'], actual.flow)
        volume.state = 'unknown'
        self.assertIsNone(building.reading(states, t, air_limit=limit).heat)
        self.assertEqual(limit.estimate(states, t, 100, 20)['airflow_source'], 'Forecast preset airflow')
        states[airflow.FLOW].state = '235.6'
        self.assertIsNone(air_limit.sample(states, t))
        states[airflow.FLOW].state = '147.8'
        limit.update(states, t)
        restored = air_limit.AirLimit()
        self.assertTrue(restored.restore(json.loads(json.dumps(limit.dump()))))
        for mode, source in ((4, airflow.BS1), (1, airflow.FLOW)):
            missing = sensors(t + 60, mode)
            missing[airflow.BS1].state = 'unknown'
            result = restored.estimate(missing, t + 60, 100, 20)
            self.assertEqual(result['airflow_m3h'], airflow.PRESETS[mode][1])
            self.assertEqual(result['airflow_entity'], source)
            self.assertEqual(result['airflow_unit'], 'm³/h')
            self.assertTrue(result['airflow_calibration'])
            self.assertEqual(result['airflow_age_seconds'], 120 if mode == 4 else 60)
            self.assertIsNone(building.reading(missing, t + 60, air_limit=restored).heat)
            self.assertNotEqual(restored.estimate(missing, t + 7300, 100, 20)['airflow_source'],
                                'Last valid airflow')

    def test_invalid_units_stale_fan_and_pre_switch_recorder_values_are_excluded(self):
        states = sensors(NOW)
        bs1 = states[airflow.BS1]
        bs1.attributes['unit_of_measurement'] = '%'
        self.assertIsNone(building.reading(states, NOW).heat)
        bs1.attributes.clear()
        self.assertEqual(building.reading(states, NOW).flow, 147.8)
        fan = states[airflow.FAN_SPEED]
        fan.state = 'unknown'
        self.assertIsNone(airflow.measurement(states, NOW))
        fan.state = '68'
        fan.last_changed = datetime.fromtimestamp(NOW + 1, timezone.utc)
        self.assertIsNone(airflow.measurement(states, NOW + 1))
        recorded = airflow.snapshot_at(states, datetime.fromtimestamp(NOW + 120, timezone.utc))
        self.assertIsNone(airflow.measurement(recorded, NOW + 120))
        fan.last_reported = datetime.fromtimestamp(NOW - 1900, timezone.utc)
        self.assertIsNone(airflow.measurement(states, NOW))

    def test_effective_limit_recovers_three_matched_cycles_from_recorder(self):
        # Five minutes of defrost plus 35 minutes at 2.64 kW -> 2.31 kW.
        outlet = 20. - (2.64 - space_heat.compressor_kw(70, 35)) * 3600 / (1.206 * 147.8)
        for reported in (70., 100.):
            events = {}
            for m in range(136):
                t = NOW + m*60
                iced = m >= 15 and (m-15) % 40 < 5
                for e, s in sensors(t, reported=reported, iced=iced, outlet=outlet).items():
                    events.setdefault(e, []).append(s)
            model = building.replay(events, NOW, t, 'Europe/Stockholm')
            self.assertEqual(len(model.capacity), 3)
            for cycle in model.capacity:
                self.assertAlmostEqual(cycle.hz, 70)
                self.assertAlmostEqual(cycle.limit, 70)
                self.assertAlmostEqual(cycle.reported_limit, reported)
                self.assertAlmostEqual(cycle.flow, 147.8)
                self.assertAlmostEqual(cycle.active_kw, 2.64)
                self.assertAlmostEqual(cycle.heat_kw, 2.31)
            samples = model.estimate(t)['capacity_samples']
            history = ventilation.replay_history(events, NOW, t)
            self.assertTrue(history.runs)
            self.assertAlmostEqual(history.runs[-1].hz, 70.)
            self.assertAlmostEqual(history.runs[-1].limit, 70.)
            slot, _ = forecast_slots(history.runs, samples=samples)
            self.assertEqual(slot['capacity_source'], 'Observed defrost cycles')
            self.assertAlmostEqual(slot['ventilation_duty'], 35/40)
            self.assertAlmostEqual(slot['sustained_heat_kw'], 2.31)
            self.assertNotEqual(forecast_slots([], mode=0, samples=samples)[0]['capacity_source'],
                                'Observed defrost cycles')
            heat, power, _ = space_heat.space_heating_estimate(70, 35, slot['sustained_heat_kw'], slot, None)
            self.assertAlmostEqual(heat, 2.31)
            self.assertAlmostEqual(power, space_heat.compressor_kw(70, 35) * 35/40)
            self.assertEqual(sum(r.steady for r in model.space_heat.runs), 3)
            for run in model.space_heat.runs:
                self.assertAlmostEqual(run.limit, 70)
                self.assertAlmostEqual(run.heat_kwh/run.hours, 2.64 if run.steady else 2.31)
                self.assertEqual(run.mode, 1)
            # With enough samples to fit both surfaces, the same downtime
            # must still enter the delivered heat and input power only once.
            runs = [*model.space_heat.runs, *(replace(r, end=r.end - 86400) for r in model.space_heat.runs)]
            table = cop_map.fit_cop_map(runs, t).table(147.8, 20., 70.)
            heat, power, support = space_heat.space_heating_estimate(70, 35, slot['sustained_heat_kw'], slot, table)
            self.assertGreater(support, .8)
            self.assertAlmostEqual(heat, 2.31)
            self.assertAlmostEqual(power, space_heat.compressor_kw(70, 35) * 35/40)

    def test_partial_load_map_does_not_determine_output_at_a_lower_fan_ceiling(self):
        runs = [space_heat.Run(NOW + i * 3600, 1., 60., 170., 20., 35., -12.,
                               2.31, .75, .125, limit=100., mode=0) for i in range(10)]
        fitted = cop_map.fit_cop_map(runs, runs[-1].end)
        self.assertGreater(fitted.table(170., 20., 100.).lookup(60., 35.)[0], .8)
        self.assertEqual(fitted.table(170., 20., 70.).lookup(70., 35.)[0], 0.)

    def test_switch_and_short_unknown_period_break_active_windows(self):
        for transition in ('missing', 'switched'):
            model = building.BuildingModel('Europe/Stockholm')
            fan = ventilation.VentilationHistory()
            for m in range(46):
                t = NOW + 60*m
                states = sensors(t, mode=0 if m >= 22 and transition == 'switched' else 1,
                                 reported=70, iced=(m in (1, 2, 45)))
                if transition == 'missing' and m == 22:
                    states[airflow.BS1].state = 'unknown'
                model.observe(building.reading(states, t))
                fan.observe(states, t)
            self.assertFalse(model.capacity)
            self.assertFalse(model.space_heat.runs)
            self.assertFalse(fan.runs)

    def test_low_load_and_legacy_windows_cannot_replace_sustained_capacity(self):
        history = ventilation.VentilationHistory()
        for m in range(91):
            t = NOW + m * 60
            history.observe(sensors(t, hz=30., reported=70., outlet=-8.), t)
        self.assertEqual(len(history.runs), 3)
        self.assertEqual(history.runs[0].hz, 30)
        self.assertEqual(history.runs[0].limit, 70)
        legacy = ventilation.VentilationHistory()
        legacy.restore({'history_checked': True, 'runs': [
            {k: v for k, v in asdict(r).items() if k not in ('hz', 'limit')} for r in history.runs]})
        self.assertFalse(legacy.history_checked)
        for runs in (history.runs, legacy.runs):
            slot, fit = forecast_slots(runs)
            self.assertEqual(fit['samples'], 0)
            self.assertEqual(slot['sustained_heat_kw'], 2.30)
        high = [replace(r, hz=70., heat_per_hz=.027) for r in history.runs]
        slot, fit = forecast_slots([*history.runs, *high])
        self.assertEqual(fit['samples'], 3)
        self.assertGreater(slot['sustained_heat_kw'], 2.30)
        self.assertLess(slot['sustained_heat_kw'], 70 * .0431)

    def test_cop_holdout_separates_load_flow_and_defrost_and_reports_coverage(self):
        runs = [space_heat.Run(NOW + i * 3600, 1., 70., 147.8, 20., 35., -16.5,
                               2.31, .85, .125, limit=70., mode=1) for i in range(10)]
        runs[8] = replace(runs[8], heat_kwh=2.41)
        runs[9] = replace(runs[9], hz=30., flow=235.6, hours=.5, mode=4)
        result = cop_map.fit_cop_map(runs, runs[-1].end).diagnostics()['cycles']['holdout']
        self.assertEqual(result['training_runs'], 8)
        full = result['load']['85%_and_above']
        self.assertEqual(full, result['airflow_m3h']['below_160'])
        self.assertEqual(full, result['defrosts_per_hour']['up_to_one'])
        self.assertEqual(full['heat_mae_kw'], .1)
        self.assertAlmostEqual(full['cop_mae'], .1/.85, places=4)
        self.assertEqual(result['load']['below_60%']['scored'], 0)
        self.assertIsNone(result['airflow_m3h']['225_and_above']['cop_mae'])
        self.assertEqual(result['defrosts_per_hour']['above_one']['held_out'], 1)
        json.dumps(result, allow_nan=False)


if __name__ == '__main__':
    unittest.main()
