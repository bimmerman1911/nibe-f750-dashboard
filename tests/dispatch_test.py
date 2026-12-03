"""Full-horizon dispatch and native-replay acceptance checks."""
import unittest
from unittest.mock import patch

from integration_test import load, engine
from joint_scenarios_test import MODEL, NOW, joint, readings, timeline

solver = load('dispatch')


class DispatchTests(unittest.TestCase):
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
        heat = sum(step['space_heat_kwh'] *
                   solver._overlap(step,first['start'],first['end'])/(step['end']-step['start'])
                   for step in reference['steps'])
        self.assertAlmostEqual(target.heat_kw[0][1], heat/(first['end']-first['start'])*3600.)
        early = [q for t,q,_,_ in target.heat_kw[1:] if t < slots[12]['start']-960.]
        late = [q for t,q,_,_ in target.heat_kw if t >= slots[12]['start']]
        self.assertGreater(sum(early)/len(early), sum(late)/len(late))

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
