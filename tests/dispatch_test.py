"""Full-horizon dispatch and native-replay acceptance checks."""
from datetime import datetime
import unittest
from unittest.mock import patch

from integration_test import load, engine
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline
from _nibe_test.inline import trial_slots
from _nibe_test.market import Market
from _nibe_test.dhw_plan import plan as hot_water_plan
from _nibe_test.work import PlanningBudget

solver = load('dispatch')


class DispatchTests(unittest.TestCase):
    def test_idle_normal_does_not_discard_dispatch_or_move_locked_command(self):
        states = readings(room=20., tank=49.)
        states[engine.DHW].state = 'Normal'
        model = {**MODEL, 'dhw_start_c': 46.}
        slots = timeline(count=12)
        gate = NOW + 600
        # A previous plan left Normal enabled even when the tank was above
        # its start threshold. The solver inherits that mode for every block.
        original = joint._search(slots, states, NOW, model, command_not_before=gate,
                                 width=1, strategy='previous', incumbent={'commands': [
                                     dict(start=NOW, end=slots[-1]['end'], offset=0., dhw_mode='Normal')]})
        def replay(mode):
            proposal = joint.HeatSchedule(tuple((cmd['start'], 1.5, 0., mode)
                                                 for cmd in original['commands']))
            return joint._search(slots, states, NOW, model, command_not_before=gate,
                                 width=4, strategy=proposal)
        result = replay('Normal')
        self.assertEqual(result['commands'][0], original['commands'][0])
        self.assertEqual(result['commands'][0]['dhw_mode'], 'Normal')
        self.assertEqual(result['commands'][1]['start'], gate)
        self.assertTrue(all(c['dhw_mode'] == 'Economy' for c in result['commands'][1:]))
        self.assertTrue(all(row['dhw_mode'] == 'Economy' and row['dhw_reason'] == 'Charging deferred'
                            for pieces in result['_command_slices'][1:] for row in pieces))
        self.assertEqual(result['horizon_end'], slots[-1]['end'])
        self.assertGreater(result['planning']['space_heat']['space_heat_kwh'], 0.)
        deferred = replay('Economy')
        self.assertEqual(result['commands'], deferred['commands'])
        self.assertEqual(result['terminal_state'], deferred['terminal_state'])
        self.assertEqual(result['model_cost'], deferred['model_cost'])

    def test_dispatch_preserves_scheduled_charges_and_morning_reserve(self):
        dawn = datetime.fromisoformat('2026-11-09T05:40:00+01:00').timestamp()
        for now, tank, requested, charging in ((NOW, 45., 'Normal', True),
                                                (NOW, 42., 'Economy', True),
                                                (dawn, 49., 'Economy', False)):
            with self.subTest(now=now, tank=tank):
                states = readings(now=now, room=20., tank=tank)
                proposal = joint.HeatSchedule(((now, 1., 0., requested),))
                result = joint._search(timeline(now=now, count=1), states, now,
                                       {**MODEL, 'dhw_start_c': 46.}, width=1, strategy=proposal)
                cmd = result['commands'][0]
                self.assertEqual(cmd['dhw_mode'], 'Normal')
                self.assertEqual(cmd['action'] == 'dhw', charging)
                if now == dawn:
                    self.assertIn('06:00', cmd['reason'])

    def test_part_load_trials_bridge_dhw_but_do_not_count_it_or_defrost_as_coasting(self):
        for actions in (('heat', 'dhw', 'off'), ('off', 'dhw', 'heat')):
            commands, slices = [], []
            for i, action in enumerate(actions):
                start, end = i * joint.COMMAND_SECONDS, (i + 1) * joint.COMMAND_SECONDS
                commands.append(dict(start=start, end=end, offset=10. if action == 'heat' else -10.,
                                     locked=False, action=action,
                                     dhw_mode='Normal' if action == 'dhw' else 'Economy'))
                slices.append([dict(activity=[joint.Activity(start, end, action, 0., 0., 0.)],
                                    space_high_minutes=16. if action == 'heat' else 0.)])
            reference = {'commands': commands, '_command_slices': slices}
            trials = list(solver.modulation_trials(reference, [-4, -2, 0, 2, 4]))
            self.assertEqual(trials, [[dict(c, offset=x) for c in commands] for x in (0, -2, 2)])
            slices[actions.index('off')][0]['defrost_minutes'] = 16.
            self.assertEqual(list(solver.modulation_trials(reference, [-2, 0, 2])), [])

    def test_flat_price_part_load_is_costed_in_native_model_even_without_solver(self):
        states = readings(room=20., tank=51., q=2.)
        slots = timeline(count=20, price=lambda i: 2.8)
        model = {**MODEL, 'room_min_c': 18.5, 'dhw_start_c': 46.}
        gate = NOW + 600
        def simulate(commands):
            return joint._search(slots, states, NOW, model, width=1, strategy='previous',
                                 incumbent={'commands': commands}, command_not_before=gate)
        for count, improve in ((5, True), (9, False)):
            switch = gate + count * 960
            original = simulate([dict(start=NOW, end=switch, offset=10., dhw_mode='Economy'),
                                 dict(start=switch, end=slots[-1]['end'], offset=-10., dhw_mode='Economy')])
            with patch.object(joint, 'dispatch', side_effect=ImportError('no solver')):
                plan, diag = joint.improve_dispatch(original, [original], slots, states, NOW,
                    model, None, 20., 84., gate, None, None, joint.selection_key, simulate)
            self.assertGreater(diag['modulation_replays'], 0)
            self.assertEqual(diag['invalid_replays'], 0)
            self.assertEqual(diag['selected'], improve)
            if not improve:
                # Cheaper alternatives leave too little heat at horizon end.
                self.assertIs(plan, original)
                continue
            self.assertEqual(plan['commands'][0], original['commands'][0])
            self.assertEqual([(c['start'], c['end'], c['dhw_mode']) for c in plan['commands']],
                             [(c['start'], c['end'], c['dhw_mode']) for c in original['commands']])
            self.assertEqual(plan['planning']['strategy'], 'Local part-load heating')
            self.assertTrue(diag['sensitivity']['accepted'])
            self.assertLess(plan['model_cost'], original['model_cost'])
            self.assertGreater(plan['planning']['space_heat']['cop'], original['planning']['space_heat']['cop'])
            self.assertEqual(plan['constraint_violation_score'], 0.)

    def test_identical_replays_keep_feasibility_cost_and_reserve(self):
        states = readings(room=18.6, tank=42.)
        states[engine.DHW].state = 'Economy'
        model = {**MODEL, 'room_min_c': 18.5, 'heat_loss_kw_per_k': .16}
        slots = [{**s, 'sustained_heat_kw': 2.4} for s in
                 timeline(count=12, price=lambda i: .5 if i < 6 else 4., outdoor=-10.)]
        base = joint._search(slots, states, NOW, model, width=1, strategy='capacity')
        cuts = [c['start'] for c in base['commands']]
        split = []
        for row in slots:
            edges = [row['start'], *(t for t in cuts if row['start'] < t < row['end']), row['end']]
            for a, b in zip(edges, edges[1:]):
                split.append({**row, 'start': a, 'end': b, 'dt': (b-a)/3600})
        objectives = []
        for rows in (slots, split, list(trial_slots(slots, [(NOW, NOW + 960)]))):
            plan = joint._search(rows, states, NOW, model, width=1, strategy='previous', incumbent=base)
            self.assertEqual(plan['commands'], base['commands'])
            self.assertEqual(plan['terminal_state'], base['terminal_state'])
            self.assertAlmostEqual(plan['model_cost'], base['model_cost'])
            self.assertAlmostEqual(plan['objective_components']['terminal_reserve'],
                                   base['objective_components']['terminal_reserve'])
            target, info = solver.dispatch(plan, model, 20., 84., 2.)
            self.assertEqual(info['status'], 'Optimal')
            self.assertTrue(any(fraction == 1 for _, _, fraction, _ in target.heat_kw))
            for _, heat, fraction, _ in target.heat_kw:
                if fraction == 1:
                    self.assertAlmostEqual(heat, 0.)
            objectives.append(info['dispatch_objective_sek'])
        for value in objectives:
            self.assertAlmostEqual(value, objectives[0])

    def test_integer_solution_reports_its_own_model_bound(self):
        problem = solver.Problem()
        buy_earlier = problem.variable(0., 1., cost=2., binary=True)
        buy_later = problem.variable(0., 1., cost=3., binary=True)
        problem.equal([(buy_earlier, 1.), (buy_later, 1.)], 1.)
        problem.fixed_cost = .7
        values, diagnostic = problem.solve(1.)
        self.assertEqual(values, [1., 0.])
        self.assertAlmostEqual(diagnostic['dispatch_objective_sek'], 2.7)
        self.assertAlmostEqual(diagnostic['dispatch_lower_bound_sek'], 2.7)

    def test_solver_uses_locked_trace_and_selects_cheaper_heat_windows(self):
        states = readings(room=19.25, tank=51.)
        states[engine.DHW].state = 'Economy'
        model = {**MODEL, 'room_min_c': 18.5, 'heat_loss_kw_per_k': .12}
        slots = [{**s, 'sustained_heat_kw': 3.2} for s in
                 timeline(count=24, price=lambda i: .5 if i<12 else 4.)]
        gate = NOW + 600
        reference = joint._search(slots,states,NOW,model,command_not_before=gate,width=1,strategy='capacity')
        with patch.object(solver, 'space_heating_estimate', wraps=solver.space_heating_estimate) as performance:
            target, diagnostic = solver.dispatch(reference, model, 20., 84., 2.)
        self.assertIsNotNone(target, diagnostic)
        minimum_speed = performance.call_args_list[0].args
        maximum_speed = next(call.args for call in performance.call_args_list if call.args[0] == 84.)
        self.assertEqual(minimum_speed[0], 20.)
        self.assertLess(minimum_speed[1], maximum_speed[1])
        self.assertEqual([x[0] for x in target.heat_kw], [c['start'] for c in reference['commands']])
        first = reference['commands'][0]
        self.assertTrue(first['locked'])
        # A standalone ten-minute simulation cannot leak heat from the
        # following unlocked command into the locked measurement.
        hold = [{**slots[0], 'end': gate, 'dt': 1/6}]
        locked = joint._search(hold, states, NOW, model, command_not_before=gate, width=1, strategy='capacity')
        self.assertAlmostEqual(target.heat_kw[0][1], locked['steps'][0]['space_heat_kwh'] * 6)
        self.assertAlmostEqual(target.heat_kw[0][1], 1.25, places=2)
        self.assertAlmostEqual(reference['steps'][0]['space_heat_kwh'] * 4, 1.90, places=2)
        early = [q for t,q,_,_ in target.heat_kw[1:] if t < slots[12]['start']-960.]
        late = [q for t,q,_,_ in target.heat_kw if t >= slots[12]['start']]
        self.assertGreater(sum(early)/len(early), sum(late)/len(late))

    def test_partial_quarters_fan_and_heater_across_both_stockholm_clock_changes(self):
        for date in ('2026-03-29T01:53:00+01:00', '2026-10-25T02:53:00+02:00'):
            now = datetime.fromisoformat(date).timestamp()
            states = readings(now, room=19.25, tank=49.)
            states[engine.DHW].state = 'Economy'
            states['sensor.vp_degree_minutes_2'].state = '-759'
            model = {**MODEL, 'room_min_c': 18.5, 'heat_loss_kw_per_k': .16, 'auxiliary_limit_kw': 6.5}
            slots = timeline(now // 900 * 900, count=11, outdoor=-10.,
                             price=lambda i: -.3 if i == 0 else .7 if i % 2 else 4.)
            slots[0]['start'] = now
            slots[-1]['end'] -= 390
            rows = list(trial_slots(slots, [(now + 180, now + 1800)]))
            for row in rows:
                fan = row['start'] >= now + 180
                row.update(ventilation_fan_kw=.11 if fan else .04, ventilation_max_hz=81 if fan else 70,
                           sustained_heat_kw=3.2)
            for minutes in (1, 5, 10):
                with self.subTest(date=date, hold=minutes):
                    ref = joint._search(rows, states, now, model, command_not_before=now + minutes * 60,
                                        width=1, strategy='capacity')
                    self.check_trace(ref, model, minutes)

    def check_trace(self, ref, model, minutes):
        trace = ref['_command_slices']
        self.assertEqual(len(trace), len(ref['commands']))
        cost = fixed = space = electric = auxiliary = 0.
        for cmd, pieces in zip(ref['commands'], trace):
            cursor = cmd['start']
            for row in pieces:
                self.assertEqual(row['locked'], cmd['locked'])
                self.assertEqual(row['start'], cursor)
                self.assertAlmostEqual(row['dt'], (row['end'] - cursor) / 3600)
                for event in row['activity']:
                    self.assertAlmostEqual(event.start, cursor, places=5)
                    cursor = event.end
                    hours = (event.end - event.start) / 3600.
                    kwh = event.compressor_kwh + hours * (event.inline_kw + row['ventilation_fan_kw'])
                    cost += kwh * row['price']
                    fixed += row['price'] * (kwh if cmd['locked'] or event.action == 'dhw'
                                             else kwh - event.compressor_kwh)
                    auxiliary += hours * event.inline_kw
                    space += event.space_heat_kwh
                    if event.action == 'dhw':
                        self.assertEqual(event.space_heat_kwh, 0.)
                    else:
                        electric += event.compressor_kwh
                self.assertAlmostEqual(cursor, row['end'], places=5)
            self.assertAlmostEqual(cursor, cmd['end'], places=5)
        self.assertGreater(auxiliary, 0.)
        self.assertAlmostEqual(auxiliary, ref['inline_kwh'])
        self.assertAlmostEqual(cost, ref['model_cost'])
        self.assertAlmostEqual(space, sum(s['space_heat_kwh'] for s in ref['steps']))
        self.assertAlmostEqual(electric, sum(s['space_electric_kwh'] for s in ref['steps']))
        with patch.object(solver.Problem, 'solve', autospec=True, side_effect=solver.Problem.solve) as solve:
            target, info = solver.dispatch(ref, model, 20., 84., 2.)
        self.assertEqual(info['status'], 'Optimal')
        self.assertAlmostEqual(solve.call_args.args[0].fixed_cost, fixed)
        self.assertAlmostEqual(target.heat_kw[0][1] * minutes / 60,
                               sum(s['space_heat_kwh'] for s in trace[0]))

    def test_elapsed_prices_and_dhw_only_ranking_ignore_artificial_splits(self):
        # The first hour is outside the terminal window. The last six
        # hours split evenly between 1 and 5, with a boundary inside a row.
        slots = timeline(count=28, price=lambda i: 1. if i < 16 else 5.)
        slots[3]['end'] += 120
        slots[4]['start'] += 120
        split = list(trial_slots(slots, [(NOW + i*900 + 15, NOW + i*900 + 240) for i in range(16, 28)]))
        for rows in (slots, split):
            market = Market(rows)
            self.assertEqual(market.terminal_price, 3.)
            self.assertEqual(market.bands(NOW), (1., 1., 5.))
            self.assertEqual(market.bands(NOW + 14*900), (5., 5., 5.))
            self.assertEqual(market.bands(NOW + 13*900 + 60), (5., 5., 5.))
        self.assertEqual(Market(timeline(count=6, price=lambda i: -2.)).terminal_price, 0.)
        states = readings(tank=44.)
        model = {**joint.DEFAULTS, **MODEL, 'frequency_reference_hz': 84., 'dhw_fraction': .6}
        plans = [hot_water_plan(rows, states, NOW, model, NOW + 300, PlanningBudget(5.)) for rows in (slots, split)]
        for plan in plans:
            self.assertEqual(plan['planning']['terminal_market_price'], 3.)
        self.assertEqual(plans[0]['commands'], plans[1]['commands'])
        self.assertAlmostEqual(plans[0]['model_cost'], plans[1]['model_cost'])

    def test_irregular_subdivision_preserves_price_strategy_and_native_results(self):
        slots = timeline(count=32, price=lambda i: 4. if i < 9 else .4 if i < 17 else 2.)
        split = list(trial_slots(slots, [(s['start'] + 67, s['end'] - 91) for s in slots[9:17]]))
        self.assertEqual(joint.cheaper_windows(slots, NOW), joint.cheaper_windows(split, NOW))
        original, revised = (joint._search(rows, readings(), NOW, MODEL, command_not_before=NOW + 300,
                                           width=1, strategy='flex') for rows in (slots, split))
        self.assertEqual(original['commands'], revised['commands'])
        self.assertEqual(original['terminal_state'], revised['terminal_state'])
        self.assertEqual(joint.selection_key(original), joint.selection_key(revised))

    def test_missing_trace_never_reconstructed_from_display_averages(self):
        reference = joint._search(timeline(count=5), readings(), NOW, MODEL, width=1, strategy='capacity')
        reference['_command_slices'][0].pop()
        target, info = solver.dispatch(reference, MODEL, 20., 84., 2.)
        self.assertIsNone(target)
        self.assertIn('gap', info['status'])
        del reference['_command_slices']
        self.assertIsNone(solver.dispatch(reference, MODEL, 20., 84., 2.)[0])

    def test_timing_edits_use_actual_space_cost_and_exclude_dhw_buying_time(self):
        pieces = [
            {'price': .1, 'space_heat_kwh': 0., 'space_electric_kwh': 0.,
             'activity': [joint.Activity(0, 360, 'dhw', 0., 0., .12)]},
            {'price': 3., 'space_heat_kwh': .4, 'space_electric_kwh': .15,
             'activity': [joint.Activity(360, 720, 'heat', 0., .4, .15)]},
            {'price': 1., 'space_heat_kwh': 0., 'space_electric_kwh': 0.,
             'activity': [joint.Activity(720, 960, 'off', 0., 0., 0.)]},
        ]
        energy = solver.heating_energy(pieces)
        self.assertAlmostEqual(energy.cost, .45)
        self.assertAlmostEqual(energy.electricity_kwh, .15)
        self.assertEqual(energy.available_seconds, 600)
        self.assertAlmostEqual(energy.price_seconds / energy.available_seconds, 2.2)

    def test_alternative_fan_cannot_change_value_of_terminal_reserves(self):
        slots = timeline(count=10, price=lambda i: 1. if i < 5 else 5.)
        model = {**MODEL, '_market': Market(slots, 70.)}
        alternate = [*slots[:-1], {**slots[-1], 'ventilation_max_hz': 45.,
                                   'sustained_heat_kw': 1., 'ventilation_loss_delta': -.01}]
        base, other = (joint._search(rows, readings(), NOW, model, strategy='capacity', width=1)
                       for rows in (slots, alternate))
        for field in ('terminal_heat_value_sek_per_kwh', 'terminal_water_heat_value_sek_per_kwh',
                      'terminal_space_cop'):
            self.assertEqual(base['planning'][field], other['planning'][field])

    def test_native_schedule_is_preserved_if_solver_fails(self):
        states = readings()
        slots = [{**s, 'sustained_heat_kw': 2.1} for s in timeline(count=4)]
        incumbent = joint.plan(slots, states, NOW, MODEL)
        with patch.object(joint, 'dispatch', side_effect=RuntimeError('solver interrupted')):
            result = joint.plan(slots, states, NOW, MODEL, optimise_dispatch=True)
        self.assertEqual(result['commands'], incumbent['commands'])
        self.assertEqual(result['model_cost'], incumbent['model_cost'])
        self.assertEqual(result['planning']['dispatch']['solves'][0]['status'], 'solver interrupted')


if __name__ == '__main__':
    unittest.main()
