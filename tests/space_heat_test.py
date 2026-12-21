"""Compressor-cycle learning and COP-aware space-heating schedules."""
from dataclasses import replace
from itertools import product
import json
from math import exp
import unittest

from integration_test import load, engine
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline
from _nibe_test.work import PlanningBudget

building = load('building')
space = load('space_heat')
cop_map = load('cop_map')


def fitted_table(rows, flow=170., inlet=20.):
    return cop_map.fit_cop_map(rows, NOW).table(flow, inlet)


def efficiency_runs():
    rows = []
    for hz, heat in ((40., 1.95), (50., 2.45), (60., 2.65), (70., 2.8), (80., 2.9)):
        for bt12 in (27., 34., 41.):
            for sample in range(5):
                rows.append(space.Run(NOW-(sample+1)*3600, 1., hz, 170., 20., bt12, -hz/6,
                                      heat*(1.-.01*(bt12-34)), .9*space.compressor_kw(hz, bt12), .1))
    return rows


class SpaceHeatTests(unittest.TestCase):
    def test_defrost_energy_and_exclusion_survive_loading_saved_runs(self):
        model = building.BuildingModel('Europe/Stockholm')
        sample = building.Reading(NOW, (19.5, 19.5), 1., 2.8, 0., 58., 84., 170., 34.,
                                  True, False, False, .8, 20., 35., -10.)
        for minute in range(108):
            reading = replace(sample, time=NOW+minute*60)
            if minute in (*range(20, 25), 72):
                reading = replace(reading, heat=0., electric_kw=.12, frequency=0., defrost=True)
            elif minute >= 91:
                reading = replace(reading, heat=0., electric_kw=1.5, dhw=True)
            elif minute == 0:
                reading = replace(reading, heat=0., electric_kw=0., frequency=0.)
            model.observe(reading)
        run = next(r for r in model.space_heat.runs if abs(r.defrost_hours-5/60) < 1e-8)
        self.assertAlmostEqual(run.heat_kwh, 47/60*2.8)
        self.assertAlmostEqual(run.electric_kwh, (47*.8+5*.12)/60)
        self.assertAlmostEqual(run.evaporator, -10.)
        restored = building.BuildingModel('Europe/Stockholm')
        restored.restore(json.loads(json.dumps(model.dump())))
        self.assertEqual(list(restored.space_heat.runs), list(model.space_heat.runs))

    def test_holdout_and_condition_neighbourhood_control_extrapolation(self):
        rows = efficiency_runs()
        table = fitted_table(rows)
        self.assertIsNone(fitted_table(rows, 235.))
        heat50, watts50, support50 = table.estimate(50., 34., 1.7, 1.)
        heat80, watts80, _ = table.estimate(80., 34., 2.8, 1.)
        self.assertGreater(support50, .5)
        self.assertGreater(heat50/watts50, heat80/watts80)
        self.assertEqual(table.estimate(50., 60., 1.7, .85),
                         (1.7, .85*space.compressor_kw(50., 60.), 0.))
        group = [row for row in rows if row.hz == 50. and row.bt12 == 34.]
        last, *train = group
        outlier = replace(last, heat_kwh=last.heat_kwh*1.5)
        self.assertIsNone(fitted_table([outlier, *train]))

    def test_broad_trend_covers_speed_gap_and_new_nearby_runs_gain_influence(self):
        rows = []
        for i, (hz, bt12, flow, inlet) in enumerate(
                product((20., 98.), (28., 38.), (150., 190.), (18., 22.)), 1):
            per_hz = .043 * (hz/50.)**-.38 * exp(-.012*(bt12-32.) + .009*(flow-170.) + .05*(inlet-20.))
            rows.append(space.Run(NOW-i*3600, 1., hz, flow, inlet, bt12, None,
                                  hz*per_hz, .9*space.compressor_kw(hz, bt12), .1))
        fit = cop_map.fit_cop_map(rows, NOW)
        table = fit.table(170., 20.)
        heat, _, support = table.estimate(50., 33., 1.3, 1.)
        self.assertIn(50, table.bands)
        self.assertNotIn(50, table.local_bands)
        self.assertGreater(heat, 1.3)
        self.assertGreater(support, 0.)
        self.assertLess(support, .50)
        self.assertGreater(fit.table(190., 20.).estimate(50., 33., 1.3, 1.)[0],
                           fit.table(150., 20.).estimate(50., 33., 1.3, 1.)[0])
        self.assertGreater(fit.table(170., 22.).estimate(50., 33., 1.3, 1.)[0],
                           fit.table(170., 18.).estimate(50., 33., 1.3, 1.)[0])
        self.assertLess(table.estimate(50., 38., 1.3, 1.)[0], table.estimate(50., 28., 1.3, 1.)[0])
        self.assertIsNone(fit.table(240., 20.))

        nearby = [space.Run(NOW-i*900, 1., 50., 170., 20., 33., None,
                                2.5, .9*space.compressor_kw(50., 33.), .1) for i in range(1, 5)]
        updated = fitted_table([*rows, *nearby])
        new_heat, _, new_support = updated.estimate(50., 33., 1.3, 1.)
        self.assertIn(50, updated.local_bands)
        self.assertGreater(new_heat, heat)
        self.assertGreater(new_support, support)

    def test_stable_part_load_is_saved_once_even_after_a_large_ramp(self):
        history = space.SpaceHeatHistory()
        sample = building.Reading(NOW, (19.5, 19.5), 1., 1.8, 0., 40., 84., 170., 32.,
                                  False, False, False, .6, 20., 33., -8.)
        previous = None
        for minute in range(90):
            current = replace(sample, time=NOW+minute*60, frequency=max(40., 100.-5*minute))
            history.observe(previous, current)
            previous = current
        steady = [run for run in history.runs if run.steady]
        self.assertEqual(len(steady), 1)
        self.assertAlmostEqual(steady[0].hz, 40.)
        self.assertAlmostEqual(steady[0].hours, .5)

    def test_stable_samples_are_adjusted_for_independently_estimated_defrost(self):
        rows = [space.Run(NOW-i*3600, .5, 40., 170., 20., 30., -8., 1.,
                          .5*space.compressor_kw(40., 30.), 0., True) for i in range(1, 5)]
        table = fitted_table(rows)
        self.assertIn(40, table.steady_bands)
        cycle = [0., 0.]
        heat, power, support = space.space_heating_estimate(
            40., 30., 1., {'defrost_minutes_per_hour': 15.}, table, cycle=cycle, hours=.25)
        self.assertEqual(cycle, [0., 0.])
        self.assertAlmostEqual(support, .55)
        self.assertAlmostEqual(heat, .45 + .55 * 2. * .75)
        self.assertAlmostEqual(power, .75 * space.compressor_kw(40., 30.))

    def test_supported_runs_change_predicted_space_heat_and_power(self):
        slots = [{**slot, 'sustained_heat_kw': 2.8} for slot in timeline(count=12, outdoor=0.)]
        states = readings(room=19.55, tank=51.)
        states[engine.DHW].state = 'Economy'
        model = {**MODEL, 'room_min_c': 18.5, 'dhw_morning_completed': True}
        table = fitted_table(efficiency_runs())
        learned = {**model, '_space_heat_flow': 170., '_space_heat_tables': {170.: table}}
        gate = slots[-1]['end']
        baseline = joint._search(slots, states, NOW, model, command_not_before=gate, strategy='capacity')
        fitted = joint._search(slots, states, NOW, learned, command_not_before=gate, strategy='capacity')
        self.assertLess(max(abs(a['hz']-b['hz']) for a,b in zip(fitted['steps'], baseline['steps'])), 1.)
        a, b = baseline['planning']['space_heat'], fitted['planning']['space_heat']
        self.assertGreater(b['space_learned_minutes'], 10.)
        self.assertGreater(sum(s['cycle_electric_kwh'] for s in fitted['steps']), 0.)
        self.assertGreater(sum(s['cycle_heat_kwh'] for s in fitted['steps']), 0.)
        self.assertEqual(sum(s['cycle_electric_kwh'] for s in baseline['steps']), 0.)
        self.assertLess(b['space_electric_kwh'], a['space_electric_kwh'])
        self.assertNotAlmostEqual(b['space_heat_kwh'], a['space_heat_kwh'])
        self.assertNotEqual(fitted['steps'][-1]['room'], baseline['steps'][-1]['room'])
        json.dumps(fitted)

    def test_planner_modulates_for_small_price_gap_and_can_coast_for_large_gap(self):
        states = readings(room=19.15, tank=52.)
        states[engine.DHW].state = 'Economy'
        table = fitted_table(efficiency_runs())
        model = {**MODEL, 'room_min_c': 18.5, 'dhw_morning_completed': True, 'heat_loss_kw_per_k': .11,
                 '_space_heat_flow': 170., '_space_heat_tables': {170.: table}}

        def plan(peak):
            slots = [{**slot, 'sustained_heat_kw': 2.8} for slot in
                     timeline(count=32, outdoor=0., price=lambda i: peak if i<8 else 1.)]
            return joint.plan(slots, states, NOW, model)

        gentle, shifted = plan(1.03), plan(9.)
        self.assertTrue(any(c['strategy'] == 'price-aware steady' for c in gentle['planning']['candidate_costs']))
        self.assertEqual(gentle['commands'][0]['action'], 'heat')
        self.assertEqual(shifted['commands'][0]['action'], 'off')
        self.assertEqual(gentle['planning']['space_heat']['space_high_minutes'], 0.)
        self.assertGreater(shifted['planning']['space_heat']['space_high_minutes'], 0.)
        for result in (gentle, shifted):
            self.assertGreaterEqual(min(s['room1'] for s in result['steps']), 18.5)

    def test_part_load_can_win_during_a_small_price_gap_without_cop_history(self):
        states = readings(room=20.3, tank=52., q=2.3)
        states[engine.DHW].state = 'Economy'
        model = {**MODEL, 'room_min_c': 19.5, 'room_max_c': 21.5, 'dhw_morning_completed': True}
        slots = [{**s, 'sustained_heat_kw': 3.2} for s in
                 timeline(count=24, outdoor=1., price=lambda i: 2. if i<8 else 1.94)]
        plan = joint.plan(slots, states, NOW, model, optimise_dispatch=True, budget=PlanningBudget(8.))
        heat = plan['planning']['space_heat']
        self.assertTrue(any(c['strategy'] == 'price-aware steady' for c in plan['planning']['candidate_costs']))
        self.assertEqual(plan['commands'][0]['action'], 'heat')
        self.assertEqual(heat['starts'], 0)
        self.assertGreater(heat['part_load_minutes'], 120.)
        self.assertEqual(heat['space_high_minutes'], 0.)
        self.assertGreaterEqual(plan['heat_balance']['coldest_room_c'], 19.5)


if __name__ == '__main__':
    unittest.main()
