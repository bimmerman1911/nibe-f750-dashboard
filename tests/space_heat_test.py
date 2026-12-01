"""Compressor-cycle learning and COP-aware space-heating schedules."""
from dataclasses import replace
import json
import unittest

from integration_test import load, engine
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline

building = load('building')
space = load('space_heat')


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
        table = space.make_table(rows, NOW, 170., 20.)
        self.assertIsNone(space.make_table(rows, NOW, 235., 20.))
        heat50, watts50, support50 = table.estimate(50., 34., 1.7, 1.)
        heat80, watts80, _ = table.estimate(80., 34., 2.8, 1.)
        self.assertGreater(support50, .5)
        self.assertGreater(heat50/watts50, heat80/watts80)
        self.assertEqual(table.estimate(50., 60., 1.7, .85),
                         (1.7, .85*space.compressor_kw(50., 60.), 0.))
        group = [row for row in rows if row.hz == 50. and row.bt12 == 34.]
        last, *train = group
        outlier = replace(last, heat_kwh=last.heat_kwh*1.5)
        self.assertIsNone(space.make_table([outlier, *train], NOW, 170., 20.))

    def test_supported_runs_change_predicted_space_heat_and_power(self):
        slots = [{**slot, 'sustained_heat_kw': 2.8} for slot in timeline(count=12, outdoor=0.)]
        states = readings(room=19.55, tank=51.)
        states[engine.DHW].state = 'Economy'
        model = {**MODEL, 'room_min_c': 18.5, 'dhw_morning_completed': True}
        table = space.make_table(efficiency_runs(), NOW, 170., 20.)
        learned = {**model, '_space_heat_flow': 170., '_space_heat_tables': {170.: table}}
        gate = slots[-1]['end']
        baseline = joint._search(slots, states, NOW, model, command_not_before=gate, strategy='capacity')
        fitted = joint._search(slots, states, NOW, learned, command_not_before=gate, strategy='capacity')
        self.assertLess(max(abs(a['hz']-b['hz']) for a,b in zip(fitted['steps'], baseline['steps'])), 1.)
        a, b = baseline['planning']['space_heat'], fitted['planning']['space_heat']
        self.assertGreater(b['space_learned_minutes'], 10.)
        self.assertLess(b['space_electric_kwh'], a['space_electric_kwh'])
        self.assertNotAlmostEqual(b['space_heat_kwh'], a['space_heat_kwh'])
        self.assertNotEqual(fitted['steps'][-1]['room'], baseline['steps'][-1]['room'])
        json.dumps(fitted)

    def test_planner_modulates_for_small_price_gap_and_can_coast_for_large_gap(self):
        states = readings(room=19.15, tank=52.)
        states[engine.DHW].state = 'Economy'
        table = space.make_table(efficiency_runs(), NOW, 170., 20.)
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


if __name__ == '__main__':
    unittest.main()
