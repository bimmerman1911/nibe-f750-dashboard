"""Out-of-time checks for the deployed house model and issued room forecasts."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest

from integration_test import engine
from adaptive_test import states_at
from joint_scenarios_test import MODEL, NOW, HeatingCurve, joint, readings, timeline, work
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
    def test_sparse_cold_nights_do_not_install_a_constant_extra_load(self):
        samples = [replace(n, heat_kwh=.1*n.degree_hours+9*n.change+5.) for n in nights()]
        fit = building.HeatBalance(.1, 9.)
        for count in range(3, 6):
            fit = fit.learn(samples[:count])
            self.assertEqual(fit.internal_gain_kw, 0.)
        fit = fit.learn(samples[:6])
        self.assertAlmostEqual(fit.internal_gain_kw, -.15)

    def test_retired_extra_loss_rechecked_once_without_changing_physics(self):
        fit = building.HeatBalance(.1, 9., -.504, evaluated_day=8,
                                   validation={'reason': 'Previous score retired, awaiting later nights'})
        history = building.BuildingModel('Europe/Stockholm')
        history.heat_balance = fit
        for i, n in enumerate(nights()):
            # The recent two nights are atypical. Include non-reference airflow.
            loss = .1 + building.AIR_HEAT * 25
            q = loss * n.degree_hours + 9 * n.change + (1.2 if i >= 6 else .08) * n.hours
            history.nights.append(replace(n, heat_kwh=q, airflow_degree_hours=n.degree_hours * 175))
        restored = building.BuildingModel('Europe/Stockholm')
        legacy = history.dump()
        del legacy['gain_windows']
        restored.restore(legacy)
        self.assertAlmostEqual(restored.heat_balance.internal_gain_kw, -.08)
        self.assertEqual(restored.heat_balance.coefficients()[:2], (.1, 9.))
        self.assertEqual(restored.heat_balance.evaluated_day, 8)
        self.assertAlmostEqual(restored.heat_balance.validation['provisional_margin_c'], .25)
        self.assertFalse(restored.estimate(NOW)['validated'])
        again = building.BuildingModel('Europe/Stockholm')
        again.restore(restored.dump())
        self.assertEqual(restored.heat_balance, again.heat_balance)
        history.heat_balance = replace(fit, validated_day=8)
        again = building.BuildingModel('Europe/Stockholm')
        legacy['heat_balance']['validated_day'] = 8
        again.restore(legacy)
        self.assertEqual(again.heat_balance, history.heat_balance)

    def test_bad_mass_fit_can_still_identify_loss(self):
        # A spurious negative relationship between drift and delivered energy
        # must not disable the independent temperature-lift fit.
        rows = [building.Night(i, 9., 9 * lift, (.13 * lift - .2) * 9 - change,
                               change, change, 150 * 9 * lift)
                for i, (lift, change) in enumerate(
                    [(10., -.4), (10., .4), (20., -.4), (20., .4), (30., -.4), (30., .4)])]
        h, c, _ = building._fit(rows, .1, 9.)
        self.assertAlmostEqual(h, .13, delta=.01)
        self.assertEqual(c, 9.)

    def test_local_balance_uses_delivery_and_airflow_without_changing_hlc(self):
        history = building.BuildingModel('Europe/Stockholm')
        for day in range(4):
            flow = 150. + day * 10
            heat = 2. + building.AIR_HEAT * (flow - 150.) * 20 - .8
            start = NOW + day * 86400
            for minute in range(-65, 241):
                history.observe(building.Reading(start + minute*60, (20., 20.), 0., heat, 0.,
                                60., 80., flow, 30., True, False, False))
        self.assertEqual(len(history.gain_windows), 4)
        self.assertEqual(history.heat_balance.coefficients(), (.1, 9., 0.))
        at = NOW + 4*86400
        profile = history.background(at, {})
        self.assertAlmostEqual(profile[3]['gain_kw'], .8 * 3 / 5)
        self.assertTrue(all(b['gain_kw'] == 0. for b in profile if b['from_hour'] != 12))
        # A new baseline should absorb a previous bias, never count it twice.
        history.heat_balance = replace(history.heat_balance, internal_gain_kw=.8)
        self.assertAlmostEqual(history.background(at, {})[3]['gain_kw'], .8)
        restored = building.BuildingModel('Europe/Stockholm')
        restored.restore(json.loads(json.dumps(history.dump())))
        restored.merge(history)
        self.assertEqual(restored.gain_windows, history.gain_windows)
        self.assertEqual(restored.background(at + 22*86400, {})[3]['days'], 0)

    def test_reject_contaminated_windows_and_unsupported_gains(self):
        model = building.BuildingModel('Europe/Stockholm')
        for day, problem in enumerate(('inline', 'gap', 'fire', 'flow')):
            for minute in range(-65, 241):
                bad = 100 <= minute < 120
                reading = building.Reading(NOW+day*86400+minute*60, (20.,20.), 0., 1.,
                    1. if bad and problem == 'inline' else 0., 40., 80.,
                    None if bad and problem == 'flow' else 150., 30., True, False, False)
                model.observe(None if bad and problem == 'gap' else reading, bad and problem == 'fire')
        self.assertFalse(model.gain_windows)
        today = datetime.fromtimestamp(NOW, model.zone).date().toordinal()
        for d, heat in enumerate((5., 5., 9.)):
            model.gain_windows.append(building.GainWindow(today-3+d, 3, 4., 80., 0., 0.,
                                                           (heat,) * len(adaptive.LAGS)))
        # A colder later day cannot confirm an optimistic gain.
        self.assertEqual(model.background(NOW, {})[3]['gain_kw'], 0.)
        model.gain_windows.clear()
        for d in range(6):
            model.gain_windows.append(building.GainWindow(today-6+d, 3, 4., 80., 0., 0.,
                                                           (12.,) * len(adaptive.LAGS)))
        self.assertAlmostEqual(model.background(NOW, {})[3]['gain_kw'], -.65)

    def test_matched_forecasts_correct_both_ways_without_stacking(self):
        for error in (-.08, .08):
            model = building.BuildingModel('Europe/Stockholm')
            checks = room_validation.RoomValidation()
            for i in range(4):
                start = NOW + i * 3600
                issued = forecast(start, 1)
                issued['model']['background_gain_kw'] = [0.] * 6
                checks.capture(issued)
                for minute in range(1, 61):
                    now = start + minute * 60
                    states = states_at(now, outdoor=4.)
                    states[engine.ROOM1].state = str(20.1-error)
                    states[engine.ROOM2].state = str(18.9-error)
                    checks.observe(states, now, SimpleNamespace(heat=2., inline=0.), False, True)
            saved = room_validation.RoomValidation()
            saved.restore(json.loads(json.dumps(checks.records)))
            params = model.heat_balance.parameters()
            feedback = saved.gain_feedback(now, params, model.zone)
            self.assertEqual(len(feedback[3]), 4)
            self.assertAlmostEqual(model.background(now, feedback)[3]['gain_kw'], .12 if error < 0 else -.12)
            # A correction already in the issued prediction is part of the level.
            for row in saved.records:
                row['issued_gains'][3] = 9*error
            self.assertAlmostEqual(saved.gain_feedback(now, params, model.zone)[3][0], 0.)
            for row in saved.records:
                row['targets']['1']['flags'] = ['changed_commands']
            self.assertFalse(saved.gain_feedback(now, params, model.zone))

    def test_weather_and_output_errors_are_removed_from_feedback(self):
        model = building.BuildingModel('Europe/Stockholm')
        params = model.heat_balance.parameters()
        checks = room_validation.RoomValidation()
        issued = forecast(NOW, 1)
        issued['model']['background_gain_kw'] = [0.] * 6
        checks.capture(issued)
        # A cooler outdoor temperature and a weaker compressor explain the
        # whole room miss once the heating system's one-hour lag is included.
        _, shortfall = adaptive.filtered_heat(0., .2, 1., 1.)
        error = (.1 * .5 + shortfall) / 9.
        for minute in range(1, 61):
            now = NOW + minute*60
            states = states_at(now, outdoor=3.5)
            states[engine.ROOM1].state = str(20.1-error)
            states[engine.ROOM2].state = str(18.9-error)
            checks.observe(states, now, SimpleNamespace(heat=1.8, inline=0.), False, True)
        self.assertAlmostEqual(checks.gain_feedback(now, params, model.zone)[3][0], 0.)
        self.assertFalse(checks.gain_feedback(now+49*3600, params, model.zone))

    def test_gain_history_rejects_bad_rows_and_repeated_local_day(self):
        history = building.BuildingModel('Europe/Stockholm')
        d = datetime.fromtimestamp(NOW, history.zone).date().toordinal() - 1
        history.gain_windows.append(building.GainWindow(d, 1, 4., 80., 0., 0.,
                                                          (8.,) * len(adaptive.LAGS)))
        data = history.dump()
        row, = data['gain_windows']
        data['gain_windows'] = [row, row, dict(row, block=6), dict(row, delivered=[float('nan')]*5),
                                dict(row, block=0, hours=5.), dict(row, block=0, hours=3.)]
        restored = building.BuildingModel('Europe/Stockholm')
        restored.restore(data)
        self.assertEqual(restored.gain_windows, history.gain_windows)

    def test_planner_and_native_curve_use_the_same_local_gain(self):
        states = readings(room=20., tank=52., q=2.)
        curve = HeatingCurve(0., 34., .6, 1.6, 30, 6., True)
        for strategy in ('steady', curve):
            def run(**options):
                return joint._search(timeline(count=8), states, NOW, {**MODEL, **options},
                                     budget=work.PlanningBudget(2.), width=1, strategy=strategy)
            corrected = run(background_gain_kw=[0.,0.,0.,.6,0.,0.])
            equivalent = run(internal_gain_kw=.6)
            self.assertAlmostEqual(corrected['terminal_state']['room_c'], equivalent['terminal_state']['room_c'])
            self.assertAlmostEqual(corrected['model_cost'], equivalent['model_cost'])
            self.assertLess(corrected['heat_balance']['net_heat_loss_kwh'], run()['heat_balance']['net_heat_loss_kwh'])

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
