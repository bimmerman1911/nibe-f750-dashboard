"""Power integration, counterfactual coverage, history replay and calendar checks."""
from datetime import datetime, timezone
import copy
import json
import unittest
from types import SimpleNamespace
from integration_test import engine, load
from adaptive_test import states_at

accounting=load('accounting')
history=load('history')
plan_costs=load('plan_costs')
BASE=datetime(2026,11,4,11,0,tzinfo=timezone.utc).timestamp() # Wed noon Stockholm

def readings(t,kw_inline=1.,tariff=2.):
    states=states_at(t,room=20,outdoor=5,q=2.5,tank=49)
    states['sensor.vp_current_compressor_frequency'].state='50'
    states['sensor.vp_condenser_bt12']=SimpleNamespace(entity_id='sensor.vp_condenser_bt12',state='45',attributes={},last_reported=datetime.fromtimestamp(t,timezone.utc))
    states['sensor.vp_power_internal_add_heat'].state=str(kw_inline)
    states['sensor.nordpool_kwh_se3_sek_3_10_025']=SimpleNamespace(state=str(tariff),attributes={'unit_of_measurement':'SEK/kWh'},last_reported=datetime.fromtimestamp(t,timezone.utc))
    states['select.vp_set_max_electrical_add']=SimpleNamespace(state='6.5 kW',attributes={},last_reported=datetime.fromtimestamp(t,timezone.utc))
    return states

class AccountingTests(unittest.TestCase):
    def test_costs_and_power_use_duration_not_sample_count(self):
        a=accounting.Accounting()
        for minute in range(16):
            a.observe(readings(BASE+minute*60),BASE+minute*60,{}, {})
        row=a.view(BASE+900)['history'][0]
        expected=50*.0161+1
        self.assertAlmostEqual(row['actual_kw'],expected)
        week=a.view(BASE+900)['week']
        wed=week[2]
        self.assertAlmostEqual(wed['actual'],expected*.25*2)
        self.assertAlmostEqual(wed['covered_hours'],.25)
        self.assertIsNotNone(wed['baseline'])
        self.assertEqual(len(week),7)
        self.assertTrue(all(day['actual'] is None and day['baseline'] is None for day in week[3:]))

    def test_missing_inputs_and_downtime_are_not_zero_or_full_coverage(self):
        a=accounting.Accounting()
        a.observe(readings(BASE),BASE,{}, {})
        a.observe(readings(BASE+3600),BASE+3600,{}, {})
        self.assertTrue(all(day['actual'] is None for day in a.view(BASE+3600)['week']))
        bad=readings(BASE+3660);bad['sensor.ovanvaning_temperature'].state='unknown'
        a.observe(bad,BASE+3660,{}, {})
        a.observe(bad,BASE+3720,{}, {})
        wed=a.view(BASE+3720)['week'][2]
        self.assertGreater(wed['actual'],0)
        self.assertIsNone(wed['baseline'])

    def test_predicted_history_is_frozen_after_the_interval_starts(self):
        a=accounting.Accounting()
        def forecast(power,inline):
            return {'generated_at':BASE,'steps':[{'start':BASE,'end':BASE+900,'compressor_kw':power,'inline_kw':inline,'price':1,'action':'heat'}]}
        a.forecast(forecast(2,.5),BASE-60)
        a.forecast(forecast(5,3),BASE+30)
        self.assertEqual(a.bins[BASE]['predicted_kw'],2.5)
        restored=accounting.Accounting();restored.restore(copy.deepcopy(a.dump()))
        self.assertEqual(restored.bins[BASE]['predicted_kw'],2.5)
        self.assertIsNone(restored.previous)
        self.assertEqual(restored.view(BASE+30)['history'][0]['inline_kw'],.5)
        imported=accounting.Accounting()
        imported.forecast(forecast(5,3),BASE-60)
        imported.merge_history(restored,BASE+30)
        self.assertEqual(imported.view(BASE+30)['history'][0]['inline_kw'],.5)
        old=copy.deepcopy(a.dump())
        del old['bins'][str(int(BASE))]['inline_kw']
        restored.restore(old)
        self.assertIsNone(restored.view(BASE+30)['history'][0]['inline_kw'])

    def test_local_midnight_splits_and_negative_prices(self):
        midnight=datetime(2026,11,5,0,0,tzinfo=accounting.ZoneInfo('Europe/Stockholm')).timestamp()
        a=accounting.Accounting()
        for t in (midnight-60,midnight+60):
            a.observe(readings(t,tariff=-1),t,{}, {})
        self.assertEqual(set(a.days),{'2026-11-04','2026-11-05'})
        self.assertTrue(all(day['actual']<0 for day in a.days.values()))
        self.assertAlmostEqual(sum(day['seconds'] for day in a.days.values()),120)

    def test_inline_estimate_history_is_separate_from_executable_power(self):
        a = accounting.Accounting()
        steps = [{'start': BASE + i*900, 'end': BASE + (i+1)*900, 'compressor_kw': 1.,
                  'inline_kw': 0., 'price': 2., 'action': 'heat'} for i in range(2)]
        part = {'start': BASE + 840, 'end': BASE + 960, 'inline_kw': 3., 'action': 'heat'}
        a.forecast({'steps': steps, 'inline_plan': {'activity': [part]}}, BASE-60)
        self.assertEqual(a.bins[BASE+900]['inline_estimate'][0]['start'], BASE+900)
        a.forecast({'steps': steps, 'inline_plan': None}, BASE+120)
        past, future = a.view(BASE+120)['history']
        self.assertEqual(past['inline_estimate'], [{**part, 'end': BASE+900}])
        self.assertEqual(past['predicted_kw'], 1.)
        self.assertIsNone(future['inline_estimate'])

    def test_split_forecast_quarter_keeps_both_activities(self):
        a = accounting.Accounting()
        common = {'price': 2., 'inline_kw': 0.}
        steps = [
            {**common, 'start': BASE, 'end': BASE + 120, 'compressor_kw': 1., 'action': 'heat'},
            {**common, 'start': BASE + 120, 'end': BASE + 900, 'compressor_kw': 2., 'action': 'dhw'},
        ]
        a.forecast({'steps': steps}, BASE - 60)
        a.forecast({'steps': steps[1:]}, BASE + 150)
        row, = a.view(BASE + 150)['history']
        self.assertAlmostEqual(row['predicted_kw'], (120 + 2 * 780) / 900)
        self.assertEqual([(event['action'], event['end'] - event['start']) for event in row['activity']],
                         [('heat', 120), ('dhw', 780)])

    def test_daily_cost_uses_observations_and_only_the_remaining_plan(self):
        a = accounting.Accounting()
        start, end = accounting.day_bounds(BASE, a.zone)
        a.days['2026-11-04'] = {'actual': 8., 'seconds': BASE - start}
        a.previous = {'time': BASE}
        step = {'start': BASE - 900, 'end': end + 1800, 'compressor_kw': 1., 'inline_kw': 0., 'price': 2.}
        forecast = {'generated_at': BASE - 60, 'steps': [step],
                    'daily_default_cost': {'day': start, 'seconds': end - start, 'sek': 27.5},
                    'inline_plan': {'power_steps': [{**step, 'compressor_kw': .5, 'inline_kw': 1.}]}}
        cost = a.daily_cost(BASE + 10, forecast, active=True, inline_allowed=False)
        self.assertEqual(cost['smart_sek'], 32.)
        self.assertEqual(cost['default_sek'], 27.5)
        self.assertFalse(cost['smart_partial'])
        self.assertFalse(cost['default_partial'])
        self.assertEqual(a.daily_cost(BASE, forecast, True, True)['smart_sek'], 44.)
        self.assertEqual(a.daily_cost(BASE, forecast, False, False)['smart_sek'], 8.)
        self.assertTrue(a.daily_cost(BASE, forecast, False, False)['smart_partial'])
        a.days['2026-11-04']['seconds'] -= 300
        self.assertTrue(a.daily_cost(BASE, forecast, True, False)['smart_partial'])
        partial = {**forecast, 'steps': [{**step, 'end': BASE + 1800}],
                   'daily_default_cost': {'day': start, 'seconds': 17 * 3600, 'sek': 18.}}
        cost = a.daily_cost(BASE, partial, True, False)
        self.assertEqual(cost['smart_sek'], 9.)
        self.assertTrue(cost['smart_partial'])
        self.assertEqual(cost['default_sek'], 18.)
        self.assertTrue(cost['default_partial'])
        self.assertIsNone(a.daily_cost(end, forecast, True, False)['default_sek'])

    def test_daily_default_matches_midnight_reserve_of_the_costed_plan(self):
        a = accounting.Accounting()
        start, end = accounting.day_bounds(BASE, a.zone)
        a.days['2026-11-04'] = {'actual': 8., 'seconds': BASE - start}
        a.previous = {'time': BASE}
        midnight = {'start': BASE, 'end': end, 'compressor_kw': 1., 'inline_kw': 0., 'price': 2.,
                    'reserve': {'building_c': 19., 'tank_c': 48., 'in_transit_kwh': .5}}
        tomorrow = {**midnight, 'start': end, 'end': end + 1800,
                    'reserve': {'building_c': 20., 'tank_c': 50., 'in_transit_kwh': 1.}}
        inline = {**midnight, 'compressor_kw': .5, 'inline_kw': 1.,
                  'reserve': {'building_c': 21., 'tank_c': 52., 'in_transit_kwh': 1.5}}
        forecast = {'generated_at': BASE, 'steps': [midnight, tomorrow],
                    'inline_plan': {'power_steps': plan_costs.power_rows([inline])},
                    'daily_default_cost': {'day': start, 'seconds': end - start, 'sek': 75.,
                                           'reserve': tomorrow['reserve'],
                                           'recovery': {'price': 3., 'space_cop': 3., 'tank_cop': 2.,
                                                        'building_kwh_per_c': 9., 'tank_kwh_per_c': .25}}}
        cost = a.daily_cost(BASE, forecast, True, False)
        self.assertEqual(cost['smart_sek'], 32.)
        self.assertEqual(cost['default_raw_sek'], 75.)
        self.assertEqual(cost['default_reserve_adjustment_sek'], -10.25)
        self.assertEqual(cost['default_sek'], 64.75)
        cost = a.daily_cost(BASE, forecast, True, True)
        self.assertEqual(cost['smart_sek'], 44.)
        self.assertEqual(cost['default_reserve_adjustment_sek'], 10.25)
        self.assertEqual(cost['default_sek'], 85.25)

        missing_endpoint = {**forecast, 'steps': [{**midnight, 'end': end + 1800}]}
        incomplete_plan = {**forecast, 'steps': [{**midnight, 'start': BASE + 60}]}
        incomplete_reference = {**forecast, 'daily_default_cost': {
            **forecast['daily_default_cost'], 'seconds': end - start - 60.}}
        for unavailable in (missing_endpoint, incomplete_plan, incomplete_reference):
            cost = a.daily_cost(BASE, unavailable, True, False)
            self.assertEqual(cost['default_sek'], 75.)
            self.assertIsNone(cost['default_reserve_adjustment_sek'])
        a.days['2026-11-04']['seconds'] -= 300
        cost = a.daily_cost(BASE, forecast, True, False)
        self.assertTrue(cost['smart_partial'])
        self.assertEqual(cost['smart_sek'], 32.)
        self.assertEqual(cost['default_reserve_adjustment_sek'], -10.25)
        self.assertEqual(cost['default_sek'], 64.75)
        self.assertIsNone(a.daily_cost(BASE, forecast, False, False)['default_reserve_adjustment_sek'])

    def test_daily_cost_tracks_local_midnight_across_dst(self):
        for day, expected_hours in [('2026-03-29', 23), ('2026-10-25', 25)]:
            zone = accounting.ZoneInfo('Europe/Stockholm')
            start, end = accounting.day_bounds(datetime.fromisoformat(day + 'T12:00:00').replace(tzinfo=zone).timestamp(), zone)
            self.assertEqual((end - start) / 3600, expected_hours)

    def test_daily_reference_recovers_midnight_from_recorder_and_keeps_it_after_restart(self):
        from joint_scenarios_test import readings as native_readings
        a = accounting.Accounting()
        start, _ = accounting.day_bounds(BASE, a.zone)
        recorded = {}
        for entity, state in native_readings(start, room=19.5).items():
            state.last_updated = state.last_reported
            if entity == engine.C1:
                # The actual offset survives Recorder without actuator limits.
                state.attributes = {}
            recorded[entity] = [state]
        old = history.replay(recorded, start, start + 240, str(a.zone), {}, daily_only=True,
                             offset_attributes={'min': -10, 'max': 10, 'step': 1})
        a.daily_reference.observe(native_readings(BASE, room=20.), BASE, a.zone)
        a.daily_reference.merge(old.daily_reference)
        restored = accounting.Accounting()
        restored.restore(json.loads(json.dumps(a.dump())))
        restored.daily_reference.observe(native_readings(BASE + 900), BASE + 900, restored.zone)
        snapshot = restored.daily_reference.snapshot()
        self.assertEqual(snapshot['time'], start)
        self.assertEqual(float(snapshot['readings'][accounting.ROOM1]['state']), 19.5)
        self.assertEqual([t for t, _ in snapshot['outdoor']], [start + 240, BASE, BASE + 900])
        self.assertEqual([point[0] for point in snapshot['curve']], [start + 240])

    def test_daily_usage_recorder_fills_only_missing_intervals(self):
        a = accounting.Accounting()
        start, end = accounting.day_bounds(BASE, a.zone)
        date = datetime.fromtimestamp(start, a.zone).date().isoformat()
        a.observation_day = date
        a.observations = [(start + 120, start + 180, 2., 2.)]
        saved = json.loads(json.dumps(a.dump()))
        a = accounting.Accounting()
        a.restore(saved)
        a.previous = {'time': start + 300}
        old = accounting.Accounting()
        old.observation_day = date
        old.observations = [(start, start + 240, 1., 2.), (start + 240, start + 300, 1., -1.)]
        a.merge_day(old)
        a.merge_day(old)
        self.assertEqual([(t - start, u - start) for t, u, _, _ in a.observations],
                         [(0, 120), (120, 180), (180, 240), (240, 300)])
        forecast = {'generated_at': start + 300, 'steps': [
            {'start': start + 300, 'end': end, 'price': 0., 'compressor_kw': 1., 'inline_kw': 0.}
        ]}
        daily = a.daily_cost(start + 300, forecast, True, False)
        self.assertAlmostEqual(daily['smart_sek'], (180 * 2 + 60 * 4 - 60) / 3600.)
        self.assertFalse(daily['smart_partial'])

    def test_merge_and_historical_replay(self):
        old={}
        for minute in range(16):
            for id,state in readings(BASE+minute*60).items():
                state.last_updated=datetime.fromtimestamp(BASE+minute*60,timezone.utc)
                old.setdefault(id,[]).append(state)
        replay=history.replay(old,BASE,BASE+900,'Europe/Stockholm',{})
        self.assertAlmostEqual(replay.days['2026-11-04']['seconds'],900)
        live=accounting.Accounting()
        live.observe(readings(BASE+900),BASE+900,{}, {})
        live.observe(readings(BASE+960),BASE+960,{}, {})
        live.merge_history(replay,BASE+900)
        self.assertAlmostEqual(live.days['2026-11-04']['seconds'],960)
        self.assertTrue(live.history_checked)

    def test_tariff_boundary_uses_published_intervals_and_unit_conversion(self):
        a=accounting.Accounting()
        for t in (BASE+840,BASE+960):
            states=readings(t,kw_inline=0,tariff=9000)
            states['sensor.nordpool_kwh_se3_sek_3_10_025'].attributes={
                'unit_of_measurement':'SEK/MWh','raw_today':[
                    {'start':datetime.fromtimestamp(BASE,timezone.utc).isoformat(),
                     'end':datetime.fromtimestamp(BASE+900,timezone.utc).isoformat(),'value':1000},
                    {'start':datetime.fromtimestamp(BASE+900,timezone.utc).isoformat(),
                     'end':datetime.fromtimestamp(BASE+1800,timezone.utc).isoformat(),'value':3000}]}
            a.observe(states,t,{}, {})
        self.assertAlmostEqual(a.days['2026-11-04']['actual'],50*.0161/60*(1+3))

    def test_incomplete_forecast_and_unknown_heater_limit_leave_comparison_blank(self):
        a=accounting.Accounting()
        for t in (BASE,BASE+60):
            states=readings(t)
            del states['select.vp_set_max_electrical_add']
            del states['sensor.nordpool_kwh_se3_sek_3_10_025']
            a.observe(states,t,{}, {'generated_at':BASE,'steps':[{'start':BASE,'end':BASE+900}]})
        self.assertIsNotNone(a.view(BASE+60)['history'][0]['actual_kw'])
        self.assertIsNone(a.view(BASE+60)['week'][2]['actual'])
        a=accounting.Accounting()
        for t in (BASE,BASE+60):
            states=readings(t)
            del states['select.vp_set_max_electrical_add']
            a.observe(states,t,{}, {})
        self.assertGreater(a.view(BASE+60)['week'][2]['actual'],0)
        self.assertIsNone(a.view(BASE+60)['week'][2]['baseline'])

if __name__=='__main__':
    unittest.main()
