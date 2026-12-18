"""Coast release, secondary saturation and persistent primary commitment."""
import unittest
from datetime import datetime,timezone
from integration_test import load,engine,Fixture,Store,runtime
from runtime_quality_test import Predictor
from joint_scenarios_test import joint,readings,timeline,NOW,MODEL
from _nibe_test.predictive import DEFAULTS
c=load('coordination')

# Rounded readings from the cold-downstairs incident. The running compressor
# sample represents the restart at 73 Hz, after the earlier stopped sample.
CAPACITY_RESPONSE = {'windows': 417, 'theta': [.444, .342, .077, 1.377], 'offset_gain': 1.467}


def cold_secondary_states():
    s = readings(room=19.1, tank=49)
    values = {
        engine.ROOM1: 19.38, engine.ROOM2: 18.87, engine.C1: 10, engine.C2: 0,
        engine.SUPPLY: 27.2, engine.REQUIRED: 50.1,
        engine.C2_SUPPLY: 27.4, engine.C2_REQUIRED: 33.6,
        'sensor.vp_degree_minutes_2': -759,
        'sensor.vp_current_compressor_frequency': 73,
        'sensor.vp_max_compressor_frequency': 75,
    }
    from types import SimpleNamespace
    for entity, value in values.items():
        if entity in s:
            s[entity].state = str(value)
        else:
            s[entity] = SimpleNamespace(state=str(value), attributes={}, last_reported=s[engine.C1].last_reported)
    s[engine.C2].attributes.update(min=-10, max=10, step=1)
    return s


class CoordinationTests(unittest.TestCase):
    def test_supply_target_must_finish_settling_after_primary_write(self):
        states = readings()
        written = NOW - 903
        states[engine.C1].last_changed = datetime.fromtimestamp(written + 40, timezone.utc)
        target = states[engine.REQUIRED]
        target.last_changed = datetime.fromtimestamp(NOW - 60, timezone.utc)
        self.assertTrue(engine.primary_target_settling(states, NOW, written))
        target.last_changed = datetime.fromtimestamp(NOW - 300, timezone.utc)
        self.assertFalse(engine.primary_target_settling(states, NOW, written))

    def test_compressor_only_simulation_holds_at_native_degree_minute_floor(self):
        states = readings(room=19., tank=52., q=4.2)
        states[engine.SUPPLY].state = '30'
        states[engine.REQUIRED].state = '40'
        states['sensor.vp_degree_minutes_2'].state = '-743'
        slots = timeline(count=2)
        held = {'commands': [{'start': NOW, 'end': slots[-1]['end'], 'offset': 0, 'dhw_mode': 'Economy'}]}
        result = joint._search(slots, states, NOW, MODEL, strategy='previous', incumbent=held)
        self.assertEqual(result['steps'][-1]['degree_minutes'], -759.)
        with_aux = joint._search(slots, states, NOW, {**MODEL, 'auxiliary_limit_kw': 6.5},
                                 strategy='previous', incumbent=held)
        self.assertLess(with_aux['steps'][-1]['degree_minutes'], -759.)

    def test_cold_secondary_uses_sustainable_primary_target_in_plan_and_dispatch(self):
        s = cold_secondary_states()
        options = {**MODEL, 'room_min_c': 19.}
        model = {**options, 'frequency_reference_hz': 75., 'dhw_morning_completed': True}
        slots = timeline(count=4, outdoor=0.)
        plan = joint._search(slots, s, NOW, model, CAPACITY_RESPONSE, max_hz=75.,
                             command_not_before=NOW+120, strategy='flex')
        balance = plan['planning']['capacity_balance']
        plateau_supply = float(s[engine.C2_SUPPLY].state) + 1.
        self.assertTrue(plateau_supply < balance['target_c'] < 33.)
        self.assertEqual(plan['commands'][0]['offset'], 10.)
        self.assertTrue(plan['commands'][0]['locked'])
        self.assertEqual(plan['commands'][1]['offset'], balance['offset'])
        self.assertTrue(plan['commands'][1]['capacity_balance'])
        # Check the actual native model, including the margin for rising supply.
        native = load('native')
        dm_after = native.primary_degree_minutes_step(-759, plateau_supply, balance['target_c'], 16/60)
        self.assertLess(dm_after, -759)
        self.assertEqual(native.response_step(4.2, balance['target_c']-plateau_supply, -759,
                                              16/60, CAPACITY_RESPONSE['theta'], 4.2), 4.2)
        for control in (None, {'target_c': 20., 'offset_c1': -10., 'dhw': 'Economy'}):
            result = engine.calculate(s, NOW, 12, control=control, options=options, response=CAPACITY_RESPONSE)
            self.assertEqual(dict(result['writes'])[engine.C1], balance['offset'])
            self.assertNotIn(engine.C2, dict(result['writes']))

    def test_primary_easing_requires_real_saturation_and_primary_comfort_headroom(self):
        for entity, value in ((engine.ROOM1, '19.10'), (engine.ROOM2, '19.15'),
                              ('sensor.vp_current_compressor_frequency', '0'),
                              ('sensor.vp_current_compressor_frequency', '30'),
                              ('sensor.vp_degree_minutes_2', '-100'),
                              ('sensor.vp_power_internal_add_heat', '1'),
                              (engine.C2_SUPPLY, 'unknown'),
                              (engine.C2_SUPPLY, '23'),
                              (engine.C2_REQUIRED, '26'),
                              (engine.PRIORITY, 'Hot water')):
            with self.subTest(entity=entity, value=value):
                s = cold_secondary_states()
                s[entity].state = value
                self.assertIsNone(engine.capacity_balance(s, NOW, 19., 20.5, CAPACITY_RESPONSE, 4.2))

    def test_dispatch_rechecks_saturation_for_a_planned_trim(self):
        s = cold_secondary_states()
        s[engine.ROOM2].state = '19.01'
        control = {'target_c': 20., 'offset_c1': -3., 'dhw': 'Economy', 'confirm_capacity_balance': True}
        result = engine.calculate(s, NOW, 12, control=control, options={'room_min_c': 19.},
                                  response=CAPACITY_RESPONSE)
        self.assertNotIn(engine.C1, dict(result['writes']))
        self.assertEqual(result['offset_c1'], 10.)

    def test_large_initial_move_and_emergency_but_no_quarter_hour_reversal(self):
        self.assertEqual(c.committed_offset(10,-5,0,0,100),10)
        self.assertEqual(c.committed_offset(-5,10,1,100,1060),10)
        self.assertEqual(c.committed_offset(-5,10,1,100,2980),-5)
        self.assertEqual(c.committed_offset(-5,10,1,100,1060,True),-5)

    def test_minimum_power_does_not_receive_full_distribution_credit(self):
        response={'heating_rate':-.046,'coasting_rate':.025,'heating_kw':4.}
        self.assertAlmostEqual(c.differential_rate(response,0,4),.025)
        self.assertAlmostEqual(c.differential_rate(response,4,4),-.046)
        self.assertGreater(c.differential_rate(response,1,4),0.)

    def test_secondary_cannot_wind_up_against_insufficient_primary_supply(self):
        h=Fixture();h.states.values.update({engine.C1:'-9',engine.C2:'9',engine.SUPPLY:'25',engine.REQUIRED:'20',engine.ROOM1:'19.5',engine.ROOM2:'19.0','sensor.vp_calculated_supply_climate_system_2':'45'})
        s={v.entity_id:v for v in h.states.async_all()}
        r=engine.calculate(s,h.time,12,control={'target_c':20,'offset_c1':-9,'dhw':'Economy'})
        self.assertNotIn(engine.C2,dict(r['writes']))
        # Once heat is available, the same room error can request more mixing.
        s[engine.SUPPLY].state='48'
        self.assertEqual(dict(engine.calculate(s,h.time,12)['writes'])[engine.C2],10)

    def test_warmer_downstairs_preference_yields_to_cold_upstairs(self):
        states = readings(room=19.2)
        states[engine.ROOM1].state, states[engine.ROOM2].state = '18.7', '19.3'
        options = {'room_min_c': 19., 'room_target_c': 20., 'room2_target_c': 21., 'room_max_c': 22.}
        control = {'target_c': 20., 'offset_c1': 3., 'dhw': 'Economy'}
        result = engine.calculate(states, NOW, 12, options=options, control=control)
        self.assertEqual(result['targets'], [20., 19.])
        self.assertEqual(dict(result['writes'])[engine.C2], -1.)
        states[engine.ROOM1].state = '19.5'
        result = engine.calculate(states, NOW, 12, options=options, control=control)
        self.assertEqual(result['targets'], [20., 20.5])
        self.assertEqual(dict(result['writes'])[engine.C2], 1.)

    def test_room_floor_overrides_either_preference_even_with_a_small_deficit(self):
        for primary, secondary, upstairs in ((21., 19.5, 19.4), (19.5, 21., 18.7)):
            options = {'room_min_c': 19., 'room_target_c': primary, 'room2_target_c': secondary,
                       'room_max_c': 22.}
            states = readings(room=18.8)
            states[engine.ROOM1].state = str(upstairs)
            for control in (None, {'target_c': primary, 'offset_c1': 7., 'dhw': 'Economy'}):
                result = engine.calculate(states, NOW, 12, options=options, control=control)
                self.assertEqual(result['targets'], [primary, 19.])
                self.assertEqual(result['offset_c2'], 1. if upstairs > 18.8 else 0.)
            states[engine.ROOM2].state = '19'
            self.assertNotIn(engine.C2, dict(engine.calculate(states, NOW, 12, options=options)['writes']))

    def test_shunt_recovery_respects_capacity_grid_and_hot_water_priority(self):
        options = {'room_min_c': 19., 'room_target_c': 21., 'room2_target_c': 19.5, 'room_max_c': 22.}
        states = cold_secondary_states()
        def result():
            return engine.calculate(states, NOW, 12, persistent_shortfall=True, options=options)
        self.assertEqual(result()['offset_c2'], 0.)  # secondary target already exceeds BT61
        states[engine.C2_REQUIRED].state = 'unknown'
        self.assertEqual(result()['offset_c2'], 0.)  # measured C2 already at the supply limit
        states[engine.C2_REQUIRED].state = '24'
        states[engine.C2_SUPPLY].state = '24'
        states[engine.C2].attributes['step'] = .5
        self.assertEqual(result()['offset_c2'], .5)
        states[engine.C2].state = '10'
        self.assertEqual(result()['offset_c2'], 10.)
        states[engine.C2].state = '-2'
        states[engine.PRIORITY].state = 'Hot water'
        self.assertEqual(result()['offset_c2'], -2.)

    def test_lower_preference_fades_continuously_at_the_floor(self):
        self.assertAlmostEqual(engine.demand_temperature(21., 18.8, -1.5, 19.), 18.8)
        self.assertAlmostEqual(engine.demand_temperature(21., 19., -1.5, 19.), 19.)
        self.assertAlmostEqual(engine.demand_temperature(21., 19.15, -1.5, 19.), 19.9)
        self.assertAlmostEqual(engine.demand_temperature(21., 19.3, -1.5, 19.), 20.8)

    def test_fireplace_cannot_lift_following_target_above_comfort_ceiling(self):
        states = readings(room=18.9)
        states[engine.ROOM1].state = '23'
        profile = ((3., 1.), (0., 0.))
        for secondary in (19.5, 20., 20.5):
            options = {'room_target_c': 20., 'room2_target_c': secondary, 'room_max_c': 21.}
            result = engine.calculate(states, NOW, 12, options=options, temporary_heat=profile)
            self.assertEqual(result['targets'][1], 21.)
            self.assertEqual(result['offset_c2'], 1.)
            self.assertLessEqual(result['offset_c1'], 0.)
        states[engine.ROOM2].state = '20.46'
        result = engine.calculate(states, NOW, 12, temporary_heat=profile)
        self.assertEqual(result['targets'][1], 20.5)
        self.assertNotIn(engine.C2, dict(result['writes']))

    def test_missing_room_releases_negative_coast_without_guessing_room_temperature(self):
        h=Fixture();h.states.values.update({engine.C1:'-10',engine.ROOM2:'unavailable'})
        s={v.entity_id:v for v in h.states.async_all()};r=engine.calculate(s,h.time,12)
        self.assertEqual(dict(r['writes'])[engine.C1],0)
        self.assertEqual(r['targets'],[])
        self.assertNotIn(engine.C2,dict(r['writes']))
        # Invalid/stale actuator state cannot authorise a guessed setting write.
        s[engine.C1].last_reported=datetime.fromtimestamp(h.time-1900,timezone.utc)
        self.assertNotIn(engine.C1,dict(engine.calculate(s,h.time,12)['writes']))

    def test_both_rooms_drive_primary_fallback_demand(self):
        h=Fixture();h.states.values.update({engine.C1:'-10',engine.ROOM1:'20',engine.ROOM2:'18.2'})
        r=engine.calculate({v.entity_id:v for v in h.states.async_all()},h.time,12)
        self.assertGreaterEqual(dict(r['writes'])[engine.C1],0)

    def test_fallback_does_not_heat_through_an_upper_comfort_breach(self):
        h=Fixture();h.states.values.update({engine.C1:'0',engine.ROOM1:'22',engine.ROOM2:'18.2'})
        r=engine.calculate({v.entity_id:v for v in h.states.async_all()},h.time,12,options={'room_max_c':21})
        self.assertEqual(dict(r['writes'])[engine.C1],-1)

    def test_planner_honours_persisted_direction_on_its_command_timeline(self):
        s=readings(room=20,tank=52);s[engine.C1].state='6'
        commands=[{'start':NOW,'end':NOW+3600,'offset':-6,'dhw_mode':'Economy'}]
        r=joint._search(timeline(count=4),s,NOW,{**MODEL,'c1_direction':1,'c1_changed':NOW-600},strategy='previous',incumbent={'commands':commands})
        self.assertTrue(all(v['offset']==6 for v in r['commands'] if v['start']<NOW+2280))

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_capacity_command_is_rechecked_when_cloud_gate_opens(self):
        h = Fixture()
        write_at = NOW + 14 * 60
        h.time = write_at - 1
        h.states.values.update({engine.C1: '-5', engine.ROOM1: '18.77', engine.ROOM2: '18.87',
            engine.SUPPLY: '29.7', engine.REQUIRED: '27.7', 'sensor.vp_degree_minutes_2': '-743',
            'sensor.vp_current_compressor_frequency': '69', 'sensor.vp_max_compressor_frequency': '70',
            'sensor.vp_hot_water_top_bt7': '51.2', 'sensor.vp_hot_water_charging_bt6': '51.2'})
        Store.saved = {'last_cycle': write_at - 902, 'last_attempt': write_at - 902,
                       'c1_direction': -1., 'c1_changed': write_at - 902}
        Store.other = {}

        class CachedPlan(Predictor):
            async def async_update(self, states, now):
                command = {'start': write_at, 'end': write_at + 960, 'offset': -10., 'dhw_mode': 'Economy',
                           'action': 'heat', 'protect_heating_capacity': True}
                held = {**command, 'start': NOW, 'end': write_at, 'offset': -5., 'locked': True}
                return {'generated_at': NOW, 'planner': 'joint',
                        'model': {**DEFAULTS, 'room_min_c': 18.5, 'room_target_c': 20., 'room_max_c': 22.},
                        'steps': [{**command, 'room': 18.8, 'water': 51.2, 'hz': 67., 'inline_kw': 0.}],
                        'commands': [held, command]}

        controller = runtime.Controller(h, clock=lambda: h.time, predictor=CachedPlan())
        await controller.async_start()
        self.assertEqual(h.calls, [])
        h.time = write_at
        await controller.async_tick()
        primary = [(when, data['value']) for when, _, _, data in h.calls if data['entity_id'] == engine.C1]
        self.assertEqual(primary, [(write_at, -3.)])
        self.assertEqual(controller.control['offset_c1'], -3.)
        await controller.async_stop()

    async def test_fallback_balances_at_the_next_permitted_write(self):
        h = Fixture()
        h.time = NOW
        h.states.values.update({e: state.state for e, state in cold_secondary_states().items()})
        Store.saved = {'last_cycle': NOW-100, 'last_attempt': NOW-100}
        Store.other = {}
        controller = runtime.Controller(h, clock=lambda: h.time)
        fit = controller.offset_learner
        fit.gain = CAPACITY_RESPONSE['offset_gain']
        fit.bank['theta'] = CAPACITY_RESPONSE['theta'][:]
        fit.count = CAPACITY_RESPONSE['windows']
        await controller.async_start()
        self.assertEqual(h.calls, [])
        h.time += 903
        await controller.async_tick()
        self.assertEqual([row[3]['entity_id'] for row in h.calls if row[1] == 'number'], [engine.C1])
        self.assertEqual(h.calls[0][3]['value'], controller.control['capacity_balance']['offset'])
        self.assertLess(controller.control['capacity_balance']['target_c'], 33.)
        await controller.async_stop()

    async def test_release_uses_existing_cloud_gate_and_survives_restart(self):
        Store.saved=None;Store.other={};h=Fixture()
        h.states.values.update({engine.C1:'-10',engine.ROOM2:'unavailable'})
        controller=runtime.Controller(h,clock=lambda:h.time,predictor=Predictor())
        await controller.async_start()
        self.assertEqual(next(d['value'] for _,_,_,d in h.calls if d['entity_id']==engine.C1),0)
        self.assertEqual(controller.data['c1_direction'],1)
        first=len(h.calls);await controller.async_stop()
        restored=runtime.Controller(h,clock=lambda:h.time,predictor=Predictor())
        await restored.async_start()
        self.assertEqual(restored.data['c1_direction'],1)
        self.assertEqual(len(h.calls),first)
        await restored.async_stop()

if __name__=='__main__':unittest.main()
