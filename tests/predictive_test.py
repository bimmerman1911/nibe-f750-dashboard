"""Forecast parsing, thermal model and background source integration checks."""
import asyncio
from datetime import datetime, timezone, timedelta
from dataclasses import replace
from math import expm1
import unittest
import sys
from types import ModuleType
from unittest.mock import patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from integration_test import load, Fixture, engine, runtime

p=load('predictive')
f=load('forecast')
BASE=1800000000.
def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()
def rows(hours=24):
    return [{'start':iso(BASE+i*3600),'end':iso(BASE+(i+1)*3600),'value':.3 if i<5 else 2.5 if i<10 else 1.} for i in range(hours)]
def weather(hours=26):
    return [{'datetime':iso(BASE-3600+i*3600),'temperature':0} for i in range(hours)]

class ModelTests(unittest.TestCase):
    def test_published_tomorrow_extends_heat_planning_beyond_24_hours(self):
        forecast = p.timeline_from_points(p.prices(rows(38), 'SEK/kWh'),
                                           p.weather_points(weather(41), '°C'), BASE)
        self.assertEqual(len(forecast), 38 * 4)
        self.assertEqual(forecast[-1]['end'], BASE + 38 * 3600)

    def test_ventilation_split_preserves_weather_sample_time(self):
        first = p.timeline(p.prices(rows(1), 'SEK/kWh'), weather(hours=3), BASE)[0]
        split = list(load('ventilation').split_slots([first], BASE + 120))
        self.assertEqual([row['outdoor_at'] for row in split], [BASE + 450] * 2)

    def test_default_curve_removes_live_offsets_and_ignores_old_curve_settings(self):
        from _nibe_test.native_curve import fit_curve
        samples = []
        for outdoor in (-6., -3., 0., 3., 6.):
            for offset in (-10., -4., 0., 4., 8.):
                samples.append((BASE, outdoor, offset, max(20., 34. - .6 * outdoor + 1.5 * offset), 6.))
            samples.append((BASE, outdoor, 0., 48. - outdoor, 10.))
        curve = fit_curve(samples, (BASE, 0., 8., 46., 6.), offset=-1., gain=2.5)
        self.assertTrue(curve.fitted_weather)
        self.assertAlmostEqual(curve.slope, .6)
        self.assertAlmostEqual(curve.offset_gain, 1.5)
        self.assertAlmostEqual(curve.target(0.), 32.5)
        self.assertAlmostEqual(curve.target(-5.), 35.5)
        self.assertEqual(curve.target(45.), 20.)

    def test_default_supply_response_learns_separate_heating_and_cooling_rates(self):
        from joint_scenarios_test import readings
        from _nibe_test.native_supply import SupplyHistory, fit_supply_response
        history = SupplyHistory()
        for i, hz in enumerate((28, 35, 40, 52, 61, 70, 80, 90, 0, 0, 0, 0, 0)):
            mode = 'Heating' if hz else 'Hot water' if i % 2 else 'Off'
            lag = 1.5 if hz else 2.5
            start = BASE + 900 * i
            room, supply = 20., 29. + i % 3
            for minute in range(11):
                now = start + minute * 60.
                states = readings(now, room=room, mode=mode)
                states[engine.SUPPLY].state = str(supply + (room + .2 * hz - supply) * -expm1(-minute / 60. / lag))
                states['sensor.vp_current_compressor_frequency'].state = str(hz or 70.)
                history.observe(states, now)
        result = fit_supply_response(history.windows.values())
        self.assertEqual((result.heating_windows, result.cooling_windows), (8, 5))
        self.assertAlmostEqual(result.degrees_per_hz, .2)
        self.assertEqual(result.heating_hours, 1.5)
        self.assertEqual(result.cooling_hours, 2.5)
        self.assertIsNone(fit_supply_response([]).degrees_per_hz)

    def test_units_negative_prices_and_dst(self):
        r=[{'start':'2026-10-25T02:00:00+02:00','end':'2026-10-25T02:00:00+01:00','price':-200}]
        result=p.prices(r,'SEK/MWh')
        self.assertEqual(result[0]['price'],-.2)
        self.assertEqual(result[0]['end']-result[0]['start'],3600)
        self.assertRaises(ValueError,p.prices,r,'SEK')
        self.assertRaises(ValueError,p.prices,[{**r[0],'price':None}],'SEK/MWh')
        self.assertRaises(ValueError,p.timestamp,'2026-10-25T02:00:00')

    def test_gaps_truncate_continuous_horizon(self):
        market=p.prices(rows(),'SEK/kWh')
        self.assertEqual(len(p.timeline(market,weather(),BASE)),96)
        self.assertEqual(len(p.timeline(market[1:],weather(),BASE)),0)
        self.assertRaises(ValueError,p.prices,rows()+rows(),'SEK/kWh')
        self.assertEqual(p.plan(p.timeline(market[:3],weather(),BASE),20,49)['steps'],[])

    def test_model_finds_schedule_and_preserves_end_reserve(self):
        slots=p.timeline(p.prices(rows(),'SEK/kWh'),weather(),BASE)
        result=p.plan(slots,20.1,49)
        self.assertEqual(result['status'],'Adaptive schedule')
        self.assertTrue(result['compressor_only'])
        self.assertEqual(result['inline_kwh'],0)
        self.assertGreaterEqual(result['steps'][-1]['room'],20)
        self.assertGreaterEqual(result['steps'][-1]['water'],48)
        self.assertTrue(all(19<=s['room']<=20.5 and 42<=s['water']<=55 for s in result['steps']))
        self.assertTrue(all(0<=s['hz']<=84 for s in result['steps']))
        self.assertTrue(any(0<s['hz']<84 for s in result['steps'] if s['dhw_mode']=='Normal'))

    def test_warmer_weather_reduces_demand_and_price_shape_changes_plan(self):
        market=p.prices(rows(),'SEK/kWh')
        cold=p.plan(p.timeline(market,weather(),BASE),20.1,49)
        warm=p.plan(p.timeline(market,[{**w,'temperature':8} for w in weather()],BASE),20.1,49)
        energy=lambda r:sum((s['compressor_kw']+s['inline_kw'])*s['dt'] for s in r['steps'])
        self.assertLess(energy(warm),energy(cold))
        changed=p.plan(p.timeline([{**r,'price':3-r['price']} for r in market],weather(),BASE),20.1,49)
        self.assertNotEqual([s['action'] for s in cold['steps']],[s['action'] for s in changed['steps']])

    def test_infeasible_limits_are_explicit(self):
        slots=p.timeline(p.prices(rows(),'SEK/kWh'),[{**w,'temperature':-50} for w in weather()],BASE)
        result=p.plan(slots,19.1,43,model={'compressor_heat_kw':1,'dhw_heat_kw':1})
        self.assertEqual(result['status'],'No feasible schedule')
        self.assertEqual(result['steps'],[])

class SourceTests(unittest.IsolatedAsyncioTestCase):
    def make(self):
        fixture=Fixture()
        fixture.time=BASE
        states={s.entity_id:s for s in fixture.states.async_all()}
        def state(id,value,attrs):
            return SimpleNamespace(entity_id=id,state=str(value),attributes=attrs,last_reported=datetime.fromtimestamp(BASE,timezone.utc))
        states.update({engine.PRICE:state(engine.PRICE,.3,{'unit_of_measurement':'SEK/kWh','raw_today':rows(),'tomorrow_valid':False}),
            'weather.home':state('weather.home','cloudy',{'temperature_unit':'°C','temperature':0}),
            'sensor.vp_hot_water_top_bt7':state('sensor.vp_hot_water_top_bt7',49,{}),
            'sensor.vp_hot_water_charging_bt6':state('sensor.vp_hot_water_charging_bt6',49,{}),
            'sensor.vp_max_compressor_frequency':state('sensor.vp_max_compressor_frequency',84,{})})
        for id,value in {'sensor.vp_degree_minutes_2':-120,'sensor.vp_current_compressor_frequency':42,'sensor.vp_current_outd_temp_bt1':0,'sensor.vp_power_internal_add_heat':0}.items():
            states[id]=state(id,value,{})
        calls=[]
        async def call(domain,service,data,**kwargs):
            calls.append((domain,service))
            if domain!='weather':
                raise AssertionError('Unexpected service')
            return {'weather.home':{'forecast':weather()}}
        async def executor(callback):
            return callback()
        hass=SimpleNamespace(services=SimpleNamespace(async_call=call),async_add_executor_job=executor)
        return hass,states,calls

    async def test_custom_nordpool_and_weather_are_read_only_and_throttled(self):
        hass,states,calls=self.make()
        predictor=f.Predictor(hass,{'weather_entity':'weather.home'})
        result=await predictor.async_update(states,BASE)
        self.assertEqual(result['status'],'Adaptive schedule')
        self.assertTrue(result['tomorrow_unavailable'])
        self.assertEqual(result['journal_context']['compressor_hz'], 42.)
        self.assertEqual(result['journal_context']['available_hz'], 84.)
        self.assertEqual(result['journal_context']['current_price'], .3)
        self.assertIsNone(result['journal_context']['tomorrow_price'])
        self.assertIsNone(result['journal_context']['today_low_price'])
        self.assertEqual(result['steps'][0]['sustained_heat_kw'], 2.)
        self.assertEqual(result['planning']['available_building_heat_kw'], 2.)
        self.assertIn('dispatch', result['planning'])
        self.assertNotIn('_command_slices', result)
        self.assertNotIn('_market', result['model'])
        estimate=result['daily_default_cost']
        self.assertEqual(estimate['seconds'], 15 * 3600)
        self.assertEqual(calls,[('weather','get_forecasts')])
        await predictor.async_update(states,BASE+60)
        self.assertEqual(len(calls),1)
        async def fail(*args,**kwargs):
            raise RuntimeError('Weather connection lost')
        hass.services.async_call=fail
        result=await predictor.async_update(states,BASE+901)
        self.assertEqual(result['steps'],[])
        self.assertEqual(result['message'],'Weather connection lost')

    async def test_later_fan_replays_preserve_the_costed_room_recovery_request(self):
        supervisor = load('supervisor')
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=3)
        states[engine.ROOM1].state = states[engine.ROOM2].state = '18.8'
        states[engine.C1].state = '8'
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'room_min_c': 19.,
                                       'heat_loss_kw_per_k': .07})
        predictor.adaptive_model = {'initial_heat_kw': 2.1, 'heating_lag_hours': 1.,
                                    'thermal_capacity_kwh_per_k': 4., 'internal_gain_kw': 1.3}
        predictor.ventilation = {'runs': [], 'active_mode': 0, 'until': 0., 'options': {}}
        checked = []
        deadline = BASE + 1.6 * 3600

        def seed(slots, states, now, model, response, low, high, **kwargs):
            commands = [{'start': now, 'end': slots[-1]['end'], 'offset': 7., 'dhw_mode': 'Economy'}]
            plan = f.replay_plan(slots, states, now, model, response, low, high, width=1,
                                 strategy='previous', incumbent={'commands': commands})
            limits = f.plan_limits([plan], plan['model'], now=now, deadline=deadline)
            f.publish_recovery(plan, limits, now)
            return plan

        def inspect(plan):
            self.assertIn('commands', plan, plan.get('message'))
            self.assertEqual(plan['commands'][0]['offset'], 7.)
            self.assertTrue(plan['recovery_plan'])
            self.assertEqual(plan['planning']['recovery_deadline'], deadline)
            live = supervisor.request({**plan, 'generated_at': BASE}, states, BASE, plan['model'])
            self.assertEqual(live['offset_c1'], 7.)
            checked.append(plan['planning']['recovery_limits']['rms_deficit_c'])

        def change(slots, ventilation, result, minimum, *, first_only):
            inspect(result)
            return [{**s, 'ventilation_loss_delta': -.008 if first_only else -.005}
                    if s['start'] >= BASE + 3600 else s for s in slots], ventilation

        with patch.object(f, 'joint_plan', side_effect=seed), \
                patch.object(f, 'ventilation_slots', side_effect=lambda slots, *_: (slots, {}, slots)), \
                patch.object(f, 'apply_coasting', side_effect=change):
            result = await predictor.async_update(states, BASE)
        inspect(result)
        self.assertEqual(len(set(checked)), 3)  # all three trajectories were assessed
        states[engine.ROOM2].state = '18.5'
        self.assertEqual(supervisor.request(result, states, BASE, result['model'])['offset_c1'], 9.)

    async def test_settled_primary_target_refreshes_plan_at_next_write(self):
        hass, states, calls = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        states[engine.C1].state = '-5'
        states[engine.REQUIRED].state = '37.2'
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.command_not_before = BASE + 840
        earlier = await predictor.async_update(states, BASE)
        self.assertEqual(earlier['planning']['initial_state']['required'], 37.2)
        states[engine.REQUIRED].state = '27.7'
        self.assertIs(await predictor.async_update(states, BASE + 839), earlier)
        self.assertEqual(len(calls), 1)
        updated = await predictor.async_update(states, BASE + 840)
        self.assertEqual(updated['planning']['initial_state']['required'], 27.7)
        self.assertIs(await predictor.async_update(states, BASE + 899), updated)
        self.assertEqual(len(calls), 2)

    async def test_independent_room_setpoints_reach_the_live_forecast(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home',
                                      'room_target_c': 20.3, 'room2_target_c': 19.2})
        plan = await predictor.async_update(states, BASE)
        self.assertEqual(plan['status'], 'Adaptive schedule')
        self.assertEqual(plan['model']['room_target_c'], 20.3)
        self.assertEqual(plan['model']['room2_target_c'], 19.2)

    async def test_reference_timeout_leaves_the_selected_forecast_available(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        with patch.object(f, 'native_curve_plan', side_effect=RuntimeError('Reference budget expired')), \
                self.assertLogs(f._LOGGER, 'WARNING'):
            result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        self.assertTrue(result['commands'])
        self.assertIsNone(result.get('daily_default_cost'))
        self.assertEqual(result['daily_default_reason'], 'Default simulation failed')

    async def test_space_heating_off_plans_hot_water_with_no_weather_or_room_readings(self):
        hass, states, _ = self.make()
        for entity in (engine.ROOM1, engine.ROOM2, engine.REQUIRED, engine.SUPPLY, engine.C1, engine.C2,
                       'sensor.vp_degree_minutes_2', 'weather.home'):
            states.pop(entity)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.space_heating_enabled = False
        predictor.command_not_before = BASE + 300
        plan = await predictor.async_update(states, BASE)
        self.assertEqual(plan['status'], 'Adaptive schedule', plan.get('message'))
        self.assertEqual(plan['planner'], 'dhw')
        self.assertTrue(plan['commands'][0]['locked'])
        self.assertEqual(plan['commands'][0]['end'], BASE + 300)
        self.assertTrue(any(step['action'] == 'dhw' for step in plan['steps']))
        self.assertTrue(all(step['action'] != 'heat' and step['offset'] == -10 and step['room'] is None
                            and step['inline_kw'] == 0 for step in plan['steps']))
        self.assertEqual(plan['dhw_deadline_shortfall_c'], 0)
        self.assertIsNone(plan.get('daily_default_cost'))
        self.assertIsNone(plan.get('inline_plan'))

    async def test_daily_default_uses_midnight_readings_and_stops_at_next_midnight(self):
        hass, states, _ = self.make()
        zone = ZoneInfo('Europe/Stockholm')
        costs = load('plan_costs')
        start, end = costs.day_bounds(BASE, zone)
        states[engine.PRICE].attributes['raw_today'] = [
            {'start': iso(start + i * 3600), 'end': iso(start + (i + 1) * 3600), 'value': 1.}
            for i in range(24)
        ]
        states[engine.PRICE].attributes['raw_tomorrow'] = [
            {'start': iso(end + i * 3600), 'end': iso(end + (i + 1) * 3600), 'value': .5}
            for i in range(24)
        ]
        states[engine.PRICE].attributes['tomorrow_valid'] = True
        midnight_states = {e: SimpleNamespace(**vars(s)) for e, s in states.items()}
        for state in midnight_states.values():
            state.last_reported = datetime.fromtimestamp(start, timezone.utc)
        midnight_states[engine.ROOM1].state = '19.0'
        reference = costs.DailyReference()
        reference.observe(midnight_states, start, zone)
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'default_curve_offset': -2})
        predictor.day_reference = {**reference.snapshot(), 'outdoor': tuple(
            (t, -1.) for t in range(int(start + 900), int(BASE), 900))}
        with patch.object(f, 'native_curve_plan', wraps=f.native_curve_plan) as native_plan:
            result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        self.assertGreater(result['horizon_end'], end)
        self.assertEqual(result['journal_context']['today_price'], 1.)
        self.assertEqual(result['journal_context']['today_low_price'], 1.)
        self.assertEqual(result['journal_context']['today_high_price'], 1.)
        self.assertEqual(result['journal_context']['tomorrow_price'], .5)
        default = result['daily_default_cost']
        self.assertEqual(default['seconds'], end - start)
        self.assertEqual(default['recovery']['price'], 1.)
        self.assertGreater(default['recovery']['space_cop'], 1.)
        self.assertGreater(default['recovery']['tank_cop'], 1.)
        self.assertEqual(default['reserve']['tank_c'], default['end_tank_c'])
        midpoint = next(step for step in result['steps'] if step['end'] == end)
        self.assertEqual(midpoint['water'], midpoint['reserve']['tank_c'])
        self.assertGreater(default['fan_kwh'], 0.)
        self.assertAlmostEqual(result['model_cost'], costs.usage(result['steps'], BASE, result['horizon_end'])['sek'])
        self.assertAlmostEqual(sum(default['profile'][name]['kwh'] for name in ('space','water'))+default['fan_kwh'], default['kwh'])
        self.assertAlmostEqual(sum(default['profile'][name]['sek'] for name in ('space','water'))+default['fan_sek'], default['sek'])
        self.assertNotIn('reserve', result['steps'][-1])
        slots, initial, time, _, _, _, _, curve, *_ = native_plan.call_args.args
        self.assertEqual((slots[0]['start'], slots[-1]['end'], time), (start, end, start))
        self.assertEqual(initial[engine.ROOM1].state, '19.0')
        self.assertNotEqual(initial[engine.ROOM1].state, states[engine.ROOM1].state)
        self.assertEqual(curve.offset, -2.)

    async def test_daily_default_uses_the_same_normal_fan_performance_as_smart_control(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        states['sensor.vp_exhaust_air_bt20'] = SimpleNamespace(
            state='20', attributes={'unit_of_measurement': '°C'},
            last_reported=datetime.fromtimestamp(BASE, timezone.utc))
        fan = load('ventilation')
        normal_runs = [fan.Run(BASE - 600. * i, 0, 0., 35., 20., 171.9, .034, .024, .15,
                               hz=84., limit=84., dhw_hz=84.)
                       for i in range(1, 5)]
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.ventilation = {'runs': normal_runs, 'active_mode': 0, 'until': 0., 'options': {}}
        with patch.object(f, 'native_curve_plan', wraps=f.native_curve_plan) as default, \
                patch.object(f, 'replay_plan', wraps=f.replay_plan) as smart:
            result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        default_slot = default.call_args.args[0][0]
        smart_slot = next(call.args[0][0] for call in smart.call_args_list
                          if call.kwargs.get('strategy') == 'flex' and call.args[0][0]['ventilation_mode'] == 0)
        self.assertEqual(result['daily_default_cost']['capacity_sources'], ['Observed ventilation performance'])
        for key in ('sustained_heat_kw', 'ventilation_max_hz', 'ventilation_duty', 'ventilation_dhw_heat_kw'):
            self.assertAlmostEqual(default_slot[key], smart_slot[key])

    async def test_myuplink_rereport_during_weather_fetch_keeps_the_forecast(self):
        hass, states, calls = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        hass.states = SimpleNamespace(async_all=lambda: list(states.values()))
        hass.services.has_service = lambda *_: False
        read_weather = hass.services.async_call
        clock = BASE

        async def weather_with_rereport(*args, **kwargs):
            nonlocal clock
            await asyncio.sleep(0)
            clock = BASE + 10
            # HA updates this field in place when myUplink repeats an unchanged value.
            states[engine.REQUIRED].last_reported = datetime.fromtimestamp(clock, timezone.utc)
            return await read_weather(*args, **kwargs)

        hass.services.async_call = weather_with_rereport
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        controller = runtime.Controller(hass, clock=lambda: clock, predictor=predictor)
        controller.offset_learner.air_limit.sustained = {'time': BASE, 'flow': 170., 'tin': 20., 'hz': 70.}
        controller.data['last_cycle'] = BASE
        with patch.object(runtime, 'adaptive_request', wraps=runtime.adaptive_request) as apply_plan:
            await controller.async_tick()
        self.assertEqual(controller.forecast['status'], 'Adaptive schedule', controller.forecast.get('message'))
        self.assertEqual(controller.forecast['generated_at'], BASE)
        self.assertTrue(controller.forecast['steps'])
        self.assertEqual(calls, [('weather', 'get_forecasts')])
        _, live_states, live_time, _ = apply_plan.call_args.args
        self.assertEqual(live_time, clock)
        self.assertEqual(live_states[engine.REQUIRED].last_reported.timestamp(), clock)

    async def test_bad_daily_history_snapshot_does_not_block_heating_forecast(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        hass.states = SimpleNamespace(async_all=lambda: list(states.values()))
        hass.services.has_service = lambda *_: False
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        controller = runtime.Controller(hass, clock=lambda: BASE, predictor=predictor)
        controller.offset_learner.air_limit.sustained = {'time': BASE, 'flow': 170., 'tin': 20., 'hz': 70.}
        controller.data['last_cycle'] = BASE
        reference = controller.accounting.daily_reference
        with patch.object(reference, 'snapshot', side_effect=TypeError('bad daily history')):
            with self.assertLogs(runtime._LOGGER, level='ERROR') as logs:
                await controller.async_tick()
        self.assertIn('Could not prepare daily reference history', logs.output[0])
        self.assertEqual(controller.forecast['status'], 'Adaptive schedule')
        self.assertTrue(controller.forecast['steps'])

    async def test_official_nordpool_converts_mwh_once_and_handles_unpublished_tomorrow(self):
        hass,states,calls=self.make()
        states[engine.PRICE].attributes={}
        registry=SimpleNamespace(async_get=lambda id:SimpleNamespace(config_entry_id='pool'))
        er=ModuleType('homeassistant.helpers.entity_registry')
        er.async_get=lambda hass:registry
        count=0
        async def call(domain,service,data,**kwargs):
            nonlocal count
            calls.append((domain,service))
            if domain=='weather':
                return {'weather.home':{'forecast':weather()}}
            count+=1
            if count>1:
                raise RuntimeError('Tomorrow unpublished')
            return {'SE3':[{'start':r['start'],'end':r['end'],'price':r['value']*1000} for r in rows()]}
        hass.services.async_call=call
        with patch.dict(sys.modules,{'homeassistant.helpers.entity_registry':er}), patch('homeassistant.util.dt.now',return_value=datetime.fromtimestamp(BASE,timezone.utc)):
            result=await f.Predictor(hass,{'weather_entity':'weather.home'}).async_update(states,BASE)
        self.assertEqual(result['status'],'Adaptive schedule')
        self.assertEqual(result['steps'][0]['price'],.3)
        self.assertTrue(result['tomorrow_unavailable'])
        self.assertEqual(count,2)

    async def test_measured_airflow_changes_heat_loss_with_ventilation_optimisation_off(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows()[:8]
        model = load('building').BuildingModel('Europe/Stockholm')
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home'})
        predictor.adaptive_model = {'building_heat_loss': model.estimate(BASE)}
        states['sensor.vp_reference_air_speed_sensor'] = SimpleNamespace(
            state='180', attributes={'unit_of_measurement': 'm³/h'},
            last_reported=datetime.fromtimestamp(BASE, timezone.utc))
        result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        self.assertEqual(result['model']['heat_loss_kw_per_k'], .1)
        self.assertAlmostEqual(result['planning']['building_heat_loss']['effective_heat_loss_kw_per_k'], .1102)
        self.assertTrue(all(abs(slot['ventilation_loss_delta'] - .0102) < 1e-8 for slot in result['steps']))

    async def test_coasting_while_making_hot_water_forecasts_minimum_airflow(self):
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        for entity, value in ((engine.ROOM1, '21.5'), (engine.ROOM2, '21.5'),
                              (engine.PRIORITY, 'Off'), (engine.DHW, 'Normal'),
                              ('sensor.vp_degree_minutes_2', '0'), ('sensor.vp_current_compressor_frequency', '0'),
                              ('sensor.vp_hot_water_top_bt7', '41'), ('sensor.vp_hot_water_charging_bt6', '41')):
            states[entity].state = value
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'room_min_c': 18.5, 'room_max_c': 24.})
        predictor.ventilation = {'runs': (), 'active_mode': 0, 'until': 0., 'options': {}}
        result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        self.assertTrue(result['ventilation']['coast_override'])
        hour = result['steps'][:4]
        self.assertTrue(any(event['action'] == 'dhw' for step in hour for event in step['activity']))
        self.assertTrue(load('ventilation').coasting_hour(hour, BASE, BASE+3600))
        self.assertTrue(all(step['ventilation_mode'] == 1 for step in hour))

    async def test_qualified_compressor_runs_reach_the_live_forecast(self):
        from space_heat_test import NOW, efficiency_runs
        hass, states, _ = self.make()
        states[engine.PRICE].attributes['raw_today'] = rows(hours=2)
        for entity, state, unit in (('sensor.vp_reference_air_speed_sensor', '170', 'm³/h'),
                                    ('sensor.vp_exhaust_air_bt20', '20', '°C')):
            states[entity] = SimpleNamespace(state=state, attributes={'unit_of_measurement': unit},
                                             last_reported=datetime.fromtimestamp(BASE, timezone.utc))
        building = load('building').BuildingModel('Europe/Stockholm')
        building.space_heat.runs.extend(replace(row, end=BASE+(row.end-NOW)) for row in efficiency_runs())
        predictor = f.Predictor(hass, {'weather_entity': 'weather.home', 'room_min_c': 19.})
        predictor.adaptive_model = {'building_heat_loss': building.estimate(BASE)}
        result = await predictor.async_update(states, BASE)
        self.assertEqual(result['status'], 'Adaptive schedule')
        observations = result['model']['space_heat_observations']
        self.assertIn(50, observations['supported_hz_by_airflow']['170.0'])
        self.assertIn(50, observations['local_hz_by_airflow']['170.0'])
        self.assertGreater(observations['global_fit']['cycles']['weight'], 0.)
        self.assertTrue(any(row['strategy'] == 'price-aware steady' for row in result['planning']['candidate_costs']))
        self.assertNotIn('_space_heat_tables', result['model'])

    async def test_missing_current_temperatures_stop_recommendations(self):
        hass,states,calls=self.make()
        states[engine.ROOM1].state='unavailable'
        result=await f.Predictor(hass,{'weather_entity':'weather.home'}).async_update(states,BASE)
        self.assertEqual(result['steps'],[])
        self.assertIn('Fresh room',result['message'])

if __name__=='__main__':
    unittest.main()
