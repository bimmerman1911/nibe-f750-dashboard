"""Out-of-time checks for the deployed house model and issued room forecasts."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest

from integration_test import engine
from adaptive_test import states_at
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline
from _nibe_test import adaptive, building, room_validation


def nights():
    lifts = (13, 23, 17, 24, 20, 28, 30, 26)
    changes = (-.65, .5, 1., -.8, -.2, .45, -.25, -.9)
    return [building.Night(i, 9., 9*lift, .13*9*lift + 12*change - .2*9, change, change, 150*9*lift)
            for i, (lift, change) in enumerate(zip(lifts, changes), 1)]


def forecast(at, hours=12):
    # Off-quarter boundaries require interpolation for each horizon.
    steps = []
    start = at
    for i in range(4*hours + 1):
        end = at + 450 + 900*i
        steps.append(dict(start=start, end=end, outdoor=4., room1=20.+.1*(end-at)/3600,
                          room2=19.-.1*(end-at)/3600, space_heat_kwh=2.*(end-start)/3600))
        start = end
    return {'plan_id': str(at), 'generated_at': at, 'model': building.HeatBalance(.1, 9.).parameters(),
            'steps': steps, 'commands': [dict(start=at, end=end, offset=0, dhw_mode='Normal')]}


def check(history, now, hours=1, error=.2, *, changed=False, outside=4., warming=False, output=2.):
    for minute in range(1, hours*60+1):
        t = now + minute*60
        states = states_at(t, outdoor=outside)
        states[engine.ROOM1].state = str(20. + minute/600 - error)
        states[engine.ROOM2].state = str(19. - minute/600 + .1)
        if changed:
            states[engine.C1].state = '5'
        history.observe(states, t, SimpleNamespace(heat=output, inline=0.), warming, True)


class BuildingValidationTests(unittest.TestCase):
    def test_exact_bounded_parameters_on_two_later_nights(self):
        rows = nights()
        fit = building.HeatBalance(.1, 9.).learn(rows)
        self.assertTrue(fit.validation['accepted'])
        self.assertEqual(fit.validation['trained_through'], 6)
        self.assertEqual(fit.validation['holdout_days'], [7, 8])
        self.assertAlmostEqual(fit.heat_loss_kw_per_k, .105)
        self.assertAlmostEqual(fit.thermal_capacity_kwh_per_k, 9.45)
        actual = sum(abs(building._temperature_change(row, fit.coefficients()) - row.change)
                     for row in rows[-2:]) / 2
        self.assertAlmostEqual(fit.holdout_mae_c, actual)
        self.assertGreater(actual, .1)
        self.assertLess(actual, fit.validation['previous']['mae_c'])
        # Changing held-out energy cannot influence the proposed parameters.
        bad = rows[:-2] + [replace(r, heat_kwh=r.heat_kwh+12.) for r in rows[-2:]]
        rejected = building.HeatBalance(.1, 9.).learn(bad)
        self.assertFalse(rejected.validation['accepted'])
        self.assertEqual(rejected.validation['challenger_parameters'], fit.parameters())
        self.assertEqual(rejected.parameters(), building.HeatBalance(.1, 9.).parameters())
        self.assertEqual(rejected.validation['previous']['mae_c'], rejected.holdout_mae_c)
        self.assertIn('exceeds', rejected.validation['reason'])
        self.assertEqual(fit.learn(rows*3), fit)
        self.assertEqual(fit.learn([*rows, replace(rows[0], day=9)]), fit)

    def test_better_average_cannot_hide_new_cold_room_risk(self):
        rows = nights()
        # The earlier nights call for more background heat. One later
        # night has little gain and the colder room is already falling.
        rows = [replace(n, heat_kwh=.1*n.degree_hours + 9*n.change - (.45 if n.day == 8 else 1.8))
                for n in rows]
        rows[-1] = replace(rows[-1], coldest_change=-1.2)
        rows[-2] = replace(rows[-2], heat_kwh=rows[-2].heat_kwh-1.8)
        fit = building.HeatBalance(.1, 9.).learn(rows)
        self.assertLess(fit.validation['challenger']['mae_c'], fit.validation['previous']['mae_c'])
        self.assertFalse(fit.validation['accepted'])
        self.assertIn('colder room', fit.validation['reason'])

    def test_lag_selection_storage_restart_and_actual_plan(self):
        model = building.BuildingModel('Europe/Stockholm')
        for n in nights():
            net = .1*n.degree_hours + 9*n.change - 1.8
            energies = tuple(net + (lag-2.)*(1 if n.day%2 == 0 else -1)*1.5 for lag in adaptive.LAGS)
            model.nights.append(replace(n, heat_kwh=energies[2], delivered_by_lag=energies))
        model.heat_balance = model.heat_balance.learn(model.nights)
        self.assertEqual(model.heat_balance.heating_lag_hours, 2.)
        restored = building.BuildingModel('Europe/Stockholm')
        restored.restore(json.loads(json.dumps(model.dump())))
        self.assertEqual(model.heat_balance, restored.heat_balance)
        restored.merge(model)
        self.assertEqual(len(restored.nights), 8)
        self.assertEqual(model.heat_balance, restored.heat_balance)
        restored.continuous_hours = 3.
        restored.heat_by_lag = {1.: .9, 2.: 1.5}
        params = {**MODEL, 'building_heat_loss': restored.estimate(NOW), 'heating_lag_hours': .5}
        plan = joint._search(timeline(count=4), readings(room=19.5, tank=53.), NOW, params,
                             width=1, strategy='flex')
        self.assertEqual(plan['model']['heating_lag_hours'], 2.)
        self.assertEqual(plan['planning']['initial_state']['stored_heat_kw'], 1.5)

    def test_legacy_score_is_retired_and_repeated_sensor_reports_cannot_train(self):
        model = building.BuildingModel('Europe/Stockholm')
        model.restore({'nights': [], 'capacity': [], 'heat_balance': dict(heat_loss_kw_per_k=.105,
                       thermal_capacity_kwh_per_k=9.45, internal_gain_kw=.13,
                       evaluated_day=8, validated_day=8, holdout_mae_c=.005)})
        self.assertIsNone(model.heat_balance.holdout_mae_c)
        self.assertEqual(model.heat_balance.heat_loss_kw_per_k, .105)
        self.assertEqual(model.heat_balance.learn(nights()), model.heat_balance)
        learner = adaptive.ThermalLearner()
        states = states_at(NOW)
        for i in range(31):
            learner.update(states, NOW+i*60, 12)
        self.assertEqual(learner.count, 0)


class IndoorValidationTests(unittest.TestCase):
    def test_frozen_interpolated_room_forecasts_all_horizons_and_restart(self):
        history = room_validation.RoomValidation()
        original = forecast(NOW)
        history.capture(original)
        original['steps'][4]['room1'] = 35.
        history.capture(original)
        restored = room_validation.RoomValidation()
        restored.restore(json.loads(json.dumps(history.records))*2)
        self.assertEqual(len(restored.records), 1)
        check(restored, NOW, hours=12)
        summary = restored.summary(NOW+43200)
        for h in ('1h','4h','12h'):
            a, b = summary['horizons'][h].values()
            self.assertEqual(a['reports'], 1)
            self.assertAlmostEqual(a['bias_c'], .2)
            self.assertAlmostEqual(b['bias_c'], -.1)
            self.assertAlmostEqual(b['mae_c'], .1)
            self.assertEqual(a['by_condition']['matched']['reports'], 1)
        self.assertNotIn('steps', restored.records[0])
        self.assertEqual(summary['recovery_margin_c'], 0.)
        restored.observe(states_at(NOW+43200), NOW+43200, None, False, True)
        self.assertEqual(restored.summary(NOW+43200), summary)

    def test_context_and_margin_eligibility(self):
        history = room_validation.RoomValidation()
        for i, options in enumerate(({'outside': 1.}, {'output': .7}, {'changed': True}, {'warming': True})):
            origin = NOW+i*3600
            history.capture(forecast(origin, 1))
            check(history, origin, **options)
        result = history.summary(NOW+4*3600)
        room = result['horizons']['1h']['c1']
        self.assertEqual(room['reports'], 4)
        for flag in ('weather', 'unexpected_heat', 'pump_response', 'changed_commands'):
            self.assertEqual(room['by_condition'][flag]['reports'], 1)
        self.assertEqual(room['eligible_hours'], 2)
        self.assertEqual(result['recovery_margin_c'], 0.)
        for i in range(4, 8):
            history.capture(forecast(NOW+i*3600, 1))
            check(history, NOW+i*3600, error=.6)
        self.assertEqual(history.summary(NOW+8*3600)['recovery_margin_c'], .25)
        other = building.HeatBalance(.11, 9.).parameters()
        self.assertEqual(history.summary(NOW+8*3600, other)['recovery_margin_c'], 0.)
        self.assertEqual(history.summary(NOW+9*86400)['recovery_margin_c'], 0.)

    def test_missing_and_reused_readings_and_short_horizon(self):
        history = room_validation.RoomValidation()
        start = NOW - NOW%900 + 899
        history.capture(forecast(start, 1))
        history.capture(forecast(start+2, 1))
        at = start + 3602
        states = states_at(at)
        states[engine.ROOM2].last_reported = datetime.fromtimestamp(start, timezone.utc)
        history.observe(states, at, None, False, True)
        history.observe(states, at + 300, None, False, True)
        result = history.summary(at + 300)['horizons']
        self.assertEqual(result['1h']['c1']['reports'], 1)
        self.assertEqual(result['1h']['c2']['reports'], 0)
        self.assertIsNone(result['4h']['c1']['mae_c'])
        self.assertIsNone(result['12h']['c2']['bias_c'])

    def test_compressor_margin_leaves_inline_threshold_alone(self):
        model = {**MODEL, 'room_min_c': 19., 'inline_room_min_c': 18., 'room_recovery_margin_c': .22}
        for inline, expected in ((False, 19.22), (True, 18.)):
            plan = joint._search(timeline(count=4), readings(room=19.1, tank=53.), NOW, model,
                                 width=1, strategy='flex', assess_inline_comfort=inline)
            self.assertAlmostEqual(plan['heat_balance']['recovery_floor_c'], expected)


if __name__ == '__main__':
    unittest.main()
