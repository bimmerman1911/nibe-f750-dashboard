"""Room divergence, restart memory and native start timing from the peak trace."""
import copy, math, unittest
from adaptive_test import states_at, BASE
from integration_test import load, engine
from offset_test import states as native_states
from joint_peak_test import scenario

adaptive=load('adaptive');offset=load('offset');joint=load('joint')

class ResponseTests(unittest.TestCase):
    def shunt_sample(self, minute, condition='mixing'):
        t = BASE + 60 * minute
        states = states_at(t)
        states[engine.ROOM1].state = str(20 + .1 * minute / 60)
        states[engine.ROOM2].state = str(20 - .1 * minute / 60)
        states[engine.C2].state = '-2' if condition == 'reduced' else '1'
        states[engine.C2_SUPPLY] = copy.copy(states[engine.SUPPLY])
        states[engine.C2_REQUIRED] = copy.copy(states[engine.REQUIRED])
        states[engine.C2_SUPPLY].state = '35.5' if condition == 'saturated' else '28'
        states[engine.C2_REQUIRED].state = '39' if condition == 'saturated' else '28.2'
        return states

    def test_room_sharing_uses_matching_supply_and_offset_with_persistent_coverage(self):
        for kind in ('mixing', 'reduced', 'saturated'):
            learner = adaptive.ThermalLearner()
            for minute in range(31):
                learner.update(self.shunt_sample(minute, kind), BASE + 60 * minute, 12)
            response = learner.parameters()['room_response']
            self.assertAlmostEqual(response[kind + '_hours'], .5)
            self.assertAlmostEqual(response[kind + '_rate'], .1)
            self.assertAlmostEqual(response[kind + '_kw'], 2.1)
            self.assertAlmostEqual(sum(response[k + '_hours'] for k in adaptive.SHUNT_STATES), .5)
            saved = copy.deepcopy(learner.dump())
            restored = adaptive.ThermalLearner()
            self.assertTrue(restored.restore(saved))
            self.assertEqual(restored.room_response, response)
            saved['room_response'] = {k:v for k,v in response.items() if k.startswith(('heating_', 'coasting_'))}
            legacy = adaptive.ThermalLearner()
            self.assertTrue(legacy.restore(saved))
            self.assertEqual(legacy.room_response[kind + '_hours'], 0.)
            self.assertEqual(legacy.room_response['heating_rate'], response['heating_rate'])

    def test_mixed_stale_or_contaminated_windows_do_not_teach_a_shunt_response(self):
        for disturbance in ('offset', 'stale', 'missing', 'inconsistent', 'dhw', 'defrost', 'fire'):
            learner = adaptive.ThermalLearner()
            for minute in range(31):
                states = self.shunt_sample(minute)
                if minute == 15:
                    if disturbance == 'offset':
                        states[engine.C2].state = '2'
                    elif disturbance == 'stale':
                        states[engine.C2_SUPPLY].last_reported = self.shunt_sample(0)[engine.C2].last_reported
                    elif disturbance == 'missing':
                        del states[engine.C2_REQUIRED]
                    elif disturbance == 'inconsistent':
                        states[engine.C2_SUPPLY].state = '52'
                    elif disturbance == 'dhw':
                        states[engine.PRIORITY].state = 'Hot water'
                    elif disturbance == 'defrost':
                        states['sensor.vp_status'] = copy.copy(states[engine.PRIORITY])
                        states['sensor.vp_status'].state = 'Defrosting'
                if disturbance == 'fire':
                    states[engine.ROOM1].state = str(20. + minute * .05)
                learner.update(states, BASE + minute * 60, 12, observed_heat_kw=2.1)
            self.assertEqual(learner.room_response['mixing_hours'], 0., disturbance)
            if disturbance in ('dhw', 'defrost', 'fire'):
                self.assertEqual(learner.room_response['heating_hours'], 0., disturbance)

    def test_shunt_evidence_only_redistributes_room_heat_and_fades(self):
        from joint_scenarios_test import MODEL, timeline
        states = self.shunt_sample(0)
        response = dict(adaptive.ThermalLearner().room_response,
                        heating_kw=2.1, mixing_hours=8., mixing_kw=2.1, mixing_rate=.15)
        evidence = adaptive.shunt_evidence(states, BASE)
        self.assertAlmostEqual(adaptive.sharing_response(response, evidence)['heating_rate'], .12)
        self.assertLess(adaptive.sharing_response(response, evidence, 6.)['heating_rate'], .001)
        def replay():
            return joint._search(timeline(now=BASE, count=4), states, BASE, {**MODEL, 'room_response':response},
                                 strategy='previous', incumbent={'commands':[{'start': BASE, 'end': BASE+3600,
                                                                             'offset': 3., 'dhw_mode': 'Economy'}]})
        observed = replay()
        self.assertEqual(observed['planning']['shunt_condition'], 'mixing')
        states[engine.C2_SUPPLY].state = 'unavailable'
        generic = replay()
        self.assertIsNone(generic['planning']['shunt_condition'])
        self.assertGreater(observed['steps'][-1]['room1'], generic['steps'][-1]['room1'])
        for step, other in zip(observed['steps'], generic['steps']):
            self.assertAlmostEqual((step['room1'] + step['room2']) / 2., other['room'])
            self.assertAlmostEqual(step['degree_minutes'], other['degree_minutes'])

    def test_opposite_room_errors_are_learned_even_when_average_is_exact(self):
        learner=adaptive.ThermalLearner()
        for minute in range(61):
            t=BASE+minute*60;s=states_at(t,q=0,mode='Off')
            s[engine.ROOM1].state=str(19.74-.25*minute/60)
            s[engine.ROOM2].state=str(20.27-.03*minute/60)
            learner.update(s,t,12)
        response=learner.parameters()['room_response']
        self.assertAlmostEqual(response['coasting_rate'],-.11,places=5)
        restored=adaptive.ThermalLearner();self.assertTrue(restored.restore(copy.deepcopy(learner.dump())))
        self.assertEqual(restored.room_response,response)
        self.assertEqual(response['heating_rate'],0.)

    def test_short_restart_keeps_delayed_heat_without_training_across_gap(self):
        learner=adaptive.ThermalLearner();learner.heat_timestamp=BASE
        for bank in learner.banks:bank['heat']=2.
        restored=adaptive.ThermalLearner();self.assertTrue(restored.restore(copy.deepcopy(learner.dump())))
        restored.update(states_at(BASE+600,q=0,mode='Off'),BASE+600,12)
        self.assertAlmostEqual(restored.banks[-1]['heat'],2*math.exp(-(1/6)/4))
        self.assertEqual(restored.count,0);self.assertIsNone(restored.window)
        restored.update(states_at(BASE+8*3600,q=0,mode='Off'),BASE+8*3600,20)
        self.assertEqual(restored.banks[-1]['heat'],0.)

    def test_legacy_biased_threshold_is_replaced_by_clean_start_bracket(self):
        old=offset.OffsetLearner().dump();old.pop('start_samples');old['start_dm']=-255
        learner=offset.OffsetLearner();self.assertTrue(learner.restore(old))
        self.assertEqual(learner.start_dm,-60.)
        a=native_states(BASE,dm=-49,q=0);a[engine.PRIORITY].state='Off'
        learner.update(a,BASE,4.2)
        learner.update(native_states(BASE+60,dm=-64,q=2),BASE+60,4.2)
        self.assertAlmostEqual(learner.start_dm,-56.5)
        self.assertEqual(learner.start_source,'Bracketed starts')
        # A late cloud report with a huge degree-minute jump is not a bracket.
        learner.update(native_states(BASE+120,dm=-20,q=0),BASE+120,4.2)
        learner.update(native_states(BASE+180,dm=-900,q=2),BASE+180,4.2)
        self.assertAlmostEqual(learner.start_dm,-56.5)

    def test_native_setting_takes_priority_over_empirical_starts(self):
        from types import SimpleNamespace
        learner=offset.OffsetLearner();a=native_states()
        a['number.vp_start_compressor']=SimpleNamespace(state='-80',attributes={},last_reported=a[engine.C1].last_reported)
        learner.update(a,BASE,4.2)
        self.assertEqual(learner.parameters()['start_dm'],-80)
        self.assertEqual(learner.parameters()['start_source'],'Native setting')

    def test_dhw_transition_does_not_identify_space_heating_start(self):
        learner=offset.OffsetLearner();a=native_states(q=0,dm=-150)
        a[engine.PRIORITY].state='Hot water';learner.update(a,BASE,4.2)
        learner.update(native_states(BASE+60,dm=-200,q=2),BASE+60,4.2)
        self.assertEqual(learner.start_samples,[])

    def test_differential_prediction_is_bounded_and_conserves_average(self):
        slots,states,model,response,emitter=scenario()
        model['room_response']={'coasting_rate':-.11,'heating_rate':-.02}
        r=joint.plan(slots,states,slots[0]['start'],model,response,max_hz=89,emitter=emitter)
        self.assertTrue(any(abs((s['room2']-s['room1'])-.83)>.05 for s in r['steps']))
        self.assertTrue(all(abs((s['room1']+s['room2'])/2-s['room'])<1e-8 for s in r['steps']))
        self.assertTrue(all(abs(s['room2']-s['room1'])<=2.04 for s in r['steps']))
        self.assertLessEqual(r['constraint_violation_score'],1e-8)
        again=joint.plan(slots,states,slots[0]['start'],model,response,max_hz=89,emitter=emitter,incumbent={**r,'generated_at':slots[0]['start']})
        self.assertIn('price-aware previous',[c['strategy'] for c in again['planning']['candidate_costs']])

if __name__=='__main__':unittest.main()
