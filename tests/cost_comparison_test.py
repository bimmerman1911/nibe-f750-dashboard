"""Daily paired heat and price checks against known bills."""
from datetime import datetime
import json
import unittest

from accounting_test import BASE, readings, history
from types import SimpleNamespace
from _nibe_test import accounting, cost_comparison as cost, plan_costs
from _nibe_test.airflow import FAN_SPEED, fan_power_kw
from _nibe_test.native_curve import HeatingCurve
from joint_scenarios_test import MODEL, joint, readings as native_readings, timeline

START, END = plan_costs.day_bounds(BASE, accounting.ZoneInfo('Europe/Stockholm'))
PARAMS = dict(heat_loss_kw_per_k=.1, heating_lag_hours=1., thermal_capacity_kwh_per_k=9.,
              tank_capacity_kwh_per_k=.209)


def step(start, end, kw, price=2., *, cop=2.5, support=1., water=False, aux=0.):
    hours = (end - start)/3600.
    space = 0. if water else kw * hours
    return dict(start=start, end=end, price=price, compressor_kw=kw, inline_kw=aux,
                cycle_heat_kwh=space*cop*support, cycle_electric_kwh=space*support,
                space_heat_kwh=space*cop, space_electric_kwh=space, space_learned_minutes=hours*60*support,
                space_heating_minutes=hours*60, dhw_inline_kwh=aux*hours if water else 0.,
                room=19., outdoor=0., reserve=dict(building_c=19., tank_c=50., in_transit_kwh=1.))


def reference(steps, start=START, end=END):
    return {'day':start, **plan_costs.usage(steps,start,end),
            'profile':cost.native_profile(steps, PARAMS, start, end),
            'recovery':{'space_cop':2.5,'tank_cop':2.,'price':2.}, 'reserve':steps[-1].get('reserve')}


def bill(native, smart, start=START, end=END):
    return accounting.Accounting().daily_cost(start, {
        'generated_at':start, 'steps':smart,
        'daily_default_cost':reference(native,start,end)}, True, False)


class ComparisonTests(unittest.TestCase):
    def test_restart_recorder_and_first_live_tick_have_one_billing_boundary(self):
        first = START + 3*3600 + 51*60 + .25
        now = first + 60
        forecast = {'generated_at':now, 'steps':[step(now,END,1.)],
                    'daily_default_cost':reference([step(START,END,1.)])}
        results = []
        for overlap, late in [(0,False), (15,False), (15,True)]:
            live = accounting.Accounting()
            live.observe(readings(first),first,{}, {})
            old = accounting.Accounting()
            old.observation_day = '2026-11-04'
            old.observations = [(START,first-20,1.,2.,False,0.,None,0.),
                                (first-20,first+overlap,.8,2.,False,0.,None,0.)]
            if not late:
                live.merge_day(old)
            live.observe(readings(now),now,{}, {})
            if late:
                live.merge_day(old)
            result = live.daily_cost(now,forecast,True,False)
            self.assertEqual(live.observations[-2][1], first)
            self.assertAlmostEqual(result['recorded_sek'], (first-20-START+.8*20+1.805*60)*2/3600)
            self.assertEqual(result['comparison']['basis'], 'matched heat')
            self.assertIsNone(result['comparison_reason'])
            results.append(result)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_restore_repairs_overlap_across_tariff_boundary_without_losing_services(self):
        before = accounting.Accounting()
        before.observation_day = '2026-11-04'
        before.observations = [(START,BASE-4,.5,1.,False,0.,2.5,0.),
                               (BASE-4,BASE,.5,1.,False,0.,2.5,0.),
                               (BASE,BASE+5,.5,3.,False,0.,2.5,0.),
                               (BASE-10,BASE,2.,1.,True,0.,None,0.),
                               (BASE,BASE+50,2.,3.,True,0.,None,0.)]
        now = BASE+50
        forecast = {'generated_at':now, 'steps':[step(now,END,1.)],
                    'daily_default_cost':reference([step(START,END,1.)])}
        fixed = accounting.Accounting()
        fixed.restore(json.loads(json.dumps(before.dump())))
        self.assertEqual(fixed.observations, [(START,BASE-10,*before.observations[0][2:]),
                                              *before.observations[3:]])
        result = fixed.daily_cost(now,forecast,True,False)
        self.assertAlmostEqual(result['recorded_sek'], ((BASE-10-START)*.5+2*10+2*50*3)/3600)
        self.assertAlmostEqual(result['comparison']['smart_water_kwh'], 2*60/3600)
        self.assertIsNotNone(result['default_sek'])
        fixed.restore(json.loads(json.dumps(fixed.dump())))
        self.assertEqual(fixed.daily_cost(now,forecast,True,False), result)

    def test_duplicate_seconds_cannot_mask_a_real_gap_and_recovery_fills_it(self):
        before = accounting.Accounting()
        before.observation_day = '2026-11-04'
        before.observations = [(START,BASE-60,1.,2.),(BASE-120,BASE-60,1.,2.)]
        before.days[before.observation_day] = {'seconds':BASE-START,'actual':24.}
        fixed = accounting.Accounting()
        fixed.restore(before.dump())
        forecast = {'generated_at':BASE, 'steps':[step(BASE,END,1.)],
                    'daily_default_cost':reference([step(START,END,1.)])}
        partial = fixed.daily_cost(BASE,forecast,True,False)
        self.assertIsNone(partial['default_sek'])
        self.assertEqual(partial['comparison_reason'], 'Incomplete history')
        self.assertTrue(partial['smart_partial'])
        self.assertEqual(fixed.recorded_today(START,BASE)[1], BASE-START-60)
        before.observations = [(START,BASE,1.,2.)]
        fixed.merge_day(before)
        complete = fixed.daily_cost(BASE,forecast,True,False)
        self.assertAlmostEqual(complete['default_sek'], 48.)
        self.assertAlmostEqual(complete['smart_kwh'], 24.)

    def test_temperature_drift_and_unmatched_native_volume_cannot_change_bill(self):
        default = step(START,END,.55)
        smart = step(START,END,1.)
        default['reserve'].update(building_c=16., tank_c=41., in_transit_kwh=3.)
        smart['reserve'].update(building_c=21., tank_c=55., in_transit_kwh=.1)
        result = bill([default], [smart])
        self.assertAlmostEqual(result['default_raw_sek'],26.4)
        self.assertEqual(result['smart_sek'],48.)
        self.assertAlmostEqual(result['default_sek'],48.)
        self.assertAlmostEqual(result['default_kwh'],24.)
        self.assertEqual(result['comparison']['basis'],'matched heat')

    def test_equal_tariff_equal_use_can_still_have_different_efficiency(self):
        native = [step(START,END,1.,cop=3.)]
        less_efficient = bill(native,[step(START,END,1.,cop=2.)])
        self.assertAlmostEqual(less_efficient['default_sek'],32.)
        self.assertEqual(less_efficient['smart_sek'],48.)
        # Removing the cycle diagnostics must not remove the detailed plant's COP.
        for side in ('smart','native'):
            a = step(START,END,1.,cop=3.,support=float(side!='native'))
            b = step(START,END,1.,cop=2.,support=float(side!='smart'))
            self.assertAlmostEqual(bill([a],[b])['default_sek'],32.)

    def test_timing_and_heat_loss_effects_add_to_the_visible_difference(self):
        native = [step(START,BASE,.5,-1.),step(BASE,END,1.,3.)]
        smart = [step(START,BASE,1.,-1.),step(BASE,END,.5,3.)]
        result = bill(native,smart)
        self.assertEqual(result['smart_sek'],6.)
        details = result['comparison']
        self.assertAlmostEqual(details['timing_sek'],24.)
        # Heating earlier loses more of the energy before midnight.
        self.assertLess(details['heat_matching_sek'],0.)
        self.assertAlmostEqual(result['default_sek']-result['smart_sek'],
                               details['timing_sek']+details['heat_matching_sek'])

    def test_ventilation_extra_losses_are_not_attributed_to_default(self):
        regular = step(START,END,1.)
        boosted = dict(regular,ventilation_airflow_m3h=235.6)
        result = bill([regular],[boosted])
        self.assertLess(result['default_kwh'],24.)
        self.assertGreater(result['comparison']['ventilation_loss_difference_kwh'],0.)

    def test_space_tank_and_inline_use_their_own_tariffs(self):
        native = [step(START,BASE,1.,1.),step(BASE,END,1.,3.,water=True)]
        smart = [step(START,BASE,1.,1.,aux=.5),step(BASE,END,.25,3.,water=True,aux=.5)]
        result = bill(native,smart)
        self.assertAlmostEqual(result['smart_sek'],45.)
        self.assertAlmostEqual(result['default_sek'],14.4+18.)
        self.assertAlmostEqual(result['comparison']['water']['kwh'],6.)
        self.assertAlmostEqual(result['comparison']['space']['kwh'],14.4)

    def test_rounding_residue_is_not_a_native_hot_water_schedule(self):
        fixed = step(START,END,1.)
        fixed['space_electric_kwh'] -= 1e-13
        smart = [step(START,BASE,.8), step(BASE,END,.5,3.,water=True)]
        water = bill([fixed], smart)['comparison']['water']
        self.assertEqual(water['basis'], 'unchanged')
        self.assertEqual(water['sek'], 18.)
        self.assertEqual(water['timing_sek'], 0.)

    def test_observed_bill_locked_inline_choice_and_gaps(self):
        a = accounting.Accounting()
        a.observation_day = '2026-11-04'
        a.observations = [(START,BASE,1.,1.,False,0.,2.5,0.)]
        a.previous = {'time':BASE}
        normal = step(BASE-900,END,.5,3.)
        inline = step(BASE-900,END,.5,3.,aux=.5)
        forecast = {'generated_at':BASE-60, 'steps':[normal,step(END,END+3600,5.,10.)],
                    'inline_plan':{'power_steps':plan_costs.power_rows([inline])},
                    'daily_default_cost':reference([step(START,BASE,1.,1.),step(BASE,END,1.,3.)])}
        base = a.daily_cost(BASE,forecast,True,False)
        used = a.daily_cost(BASE,forecast,True,True)
        self.assertEqual((base['recorded_sek'],base['smart_sek'],used['smart_sek']), (12.,30.,48.))
        self.assertEqual((base['smart_kwh'],used['smart_kwh']),(18.,24.))
        self.assertLess(base['default_sek'],used['default_sek'])
        self.assertLess(used['default_kwh'],used['smart_kwh'])
        for t,active in [(BASE,False),(BASE+1201,True)]:
            incomplete = a.daily_cost(t,forecast,active,False)
            self.assertIsNone(incomplete['default_sek'])
            self.assertEqual(incomplete['comparison_reason'], 'Incomplete plan')
        forecast['daily_default_cost']['seconds']-=120.
        self.assertIsNone(a.daily_cost(BASE,forecast,True,False)['default_sek'])
        self.assertEqual(a.daily_cost(BASE,forecast,True,False)['comparison_reason'], 'Waiting for Default')
        forecast['daily_default_reason'] = 'Missing midnight readings'
        self.assertEqual(a.daily_cost(BASE,forecast,True,False)['comparison_reason'], 'Missing midnight readings')
        forecast['daily_default_cost']['seconds']+=120.
        a.observations[0] = (START+600,*a.observations[0][1:])
        partial=a.daily_cost(BASE,forecast,True,False)
        self.assertTrue(partial['smart_partial'])
        self.assertEqual(partial['comparison_reason'], 'Incomplete history')
        self.assertIsNone(partial['default_sek'])
        self.assertEqual(partial['default_raw_sek'],48.)

    def test_existing_days_retain_the_original_bill_on_upgrade_and_rollback(self):
        a=accounting.Accounting()
        a.observation_day='2026-11-04'
        a.observations=[(START,BASE,1.,2.)]
        old=accounting.Accounting()
        old.observation_day=a.observation_day
        old.observations=[(START,BASE,.9,1.,False,0.,2.4,0.)]
        forecast={'generated_at':BASE, 'steps':[step(BASE,END,1.)],
                  'daily_default_cost':reference([step(START,END,1.)])}
        before=a.daily_cost(BASE,forecast,True,False)
        self.assertEqual(before['comparison']['basis'],'timing only')
        self.assertAlmostEqual(before['default_sek'],48.)
        a.merge_day(old)
        a.merge_day(old)
        saved=json.loads(json.dumps(a.dump()))
        self.assertEqual(saved['daily_usage']['observations'],[[START,BASE,1.,2.]])
        restored=accounting.Accounting()
        restored.restore(saved)
        after=restored.daily_cost(BASE,forecast,True,False)
        self.assertEqual(after['comparison']['basis'],'matched heat')
        self.assertEqual(before['smart_sek'],after['smart_sek'])

    def test_calendar_boundaries_splits_and_negative_tariff(self):
        for date,h in [('2026-03-29',23),('2026-10-25',25)]:
            zone=accounting.ZoneInfo('Europe/Stockholm')
            t=datetime.fromisoformat(date+'T12:00:00').replace(tzinfo=zone).timestamp()
            a,b=plan_costs.day_bounds(t,zone)
            native=[step(a,b,1.,-1.)]
            smart=[step(a,t,1.,-1.),step(t,b+900,1.,-1.)]
            result=bill(native,smart,a,b)
            self.assertEqual(result['smart_kwh'],h)
            self.assertAlmostEqual(result['default_sek'],-h)

    def test_native_plant_roundtrip_including_dhw_and_a_price_change(self):
        states=native_readings(START,room=19.,tank=40.)
        slots=timeline(START,count=96)
        for i, row in enumerate(slots):
            row['ventilation_fan_kw'] = fan_power_kw(68 if i < 32 else 85)
        curve=HeatingCurve(0.,34.,.6,1.6,30,6.,True)
        plan=joint.native_curve_plan(slots,states,START,MODEL,{},20.,84.,curve,None,None)
        self.assertTrue(any(row['action']=='dhw' for row in plan['steps']))
        self.assertTrue(any(row['action']=='heat' for row in plan['steps']))
        self.assertGreater(sum(row['dhw_heat_kwh'] for row in plan['steps']),0.)
        result=bill(plan['steps'],plan_costs.power_rows(plan['steps']))
        self.assertAlmostEqual(result['smart_sek'],plan['model_cost'])
        self.assertAlmostEqual(result['comparison']['reserve_sek'],0.)
        self.assertAlmostEqual(result['comparison']['volume_sek'],0.)
        self.assertAlmostEqual(result['default_sek'],result['smart_sek'])
        self.assertAlmostEqual(result['default_raw_sek'],result['smart_sek'])

    def test_timing_weights_conserve_a_split_input(self):
        for rate,lag in [(.02,0.),(.02,1.5),(.5,2.),(0.,1.)]:
            whole=cost.retained(rate,lag,0.,24.)
            parts=sum(cost.retained(rate,lag,i/4.,.25) for i in range(96))/96.
            self.assertAlmostEqual(whole,parts)
            self.assertTrue(0. < whole <= 1.)

    def test_recorder_preserves_operating_mode_and_air_side_evidence(self):
        data = {}
        for i in range(3):
            now = START + i * 60
            states = readings(now, kw_inline=0.)
            if i:
                states['sensor.vp_priority'].state = 'Hot water'
            states['sensor.vp_condenser_bt12'].attributes['unit_of_measurement'] = '°C'
            for suffix, value, unit in [('status','Heating',''), ('exhaust_air_bt20',20.,'°C'),
                                        ('extract_air_bt21',-8.,'°C'), ('reference_air_speed_sensor',170.,'m³/h')]:
                states['sensor.vp_'+suffix] = SimpleNamespace(state=str(value),
                    attributes={'unit_of_measurement':unit}, last_reported=states['sensor.vp_priority'].last_reported)
            for name, state in states.items():
                state.last_updated = state.last_reported
                data.setdefault(name, []).append(state)
        old = history.replay(data, START, START+120, 'Europe/Stockholm', {}, daily_only=True)
        heat, water = old.observations
        self.assertFalse(heat[4])
        self.assertGreater(heat[6], 1.)
        self.assertTrue(water[4])
        self.assertIsNone(water[6])

    def test_use_entire_replay_without_reweighting_cycle_evidence(self):
        a = step(START,END,1.,cop=3.,support=.5)
        b = step(START,END,1.,cop=2.,support=.25)
        b['cycle_heat_kwh'] = 100.  # A conflicting subset cannot override total production.
        result = bill([a],[b])
        self.assertAlmostEqual(result['comparison']['space']['smart_cop'],2.)
        self.assertAlmostEqual(result['comparison']['space']['native_cop'],3.)
        self.assertAlmostEqual(result['default_sek'],48.*2./3.)
        self.assertAlmostEqual(bill([a],[a])['default_sek'],48.)

    def test_fan_is_paid_at_its_own_tariffs_even_while_coasting(self):
        fixed = [dict(step(START,BASE,0.,-1.),ventilation_fan_kw=.08),
                 dict(step(BASE,END,1.,3.),ventilation_fan_kw=.08)]
        smart = [dict(fixed[0],ventilation_fan_kw=.06),
                 dict(fixed[1],ventilation_fan_kw=.12)]
        result = bill(fixed,smart)
        self.assertAlmostEqual(result['smart_sek'],12*(-.06+1.12*3))
        self.assertAlmostEqual(result['default_sek'],12*(-.08+1.08*3))
        self.assertAlmostEqual(result['smart_fan']['kwh'],12*.18)
        self.assertAlmostEqual(result['comparison']['fan_difference_sek'],result['default_sek']-result['smart_sek'])
        self.assertAlmostEqual(result['comparison']['heat_matching_sek'],0.)
        self.assertAlmostEqual(result['comparison']['timing_sek'],0.)
        self.assertAlmostEqual(bill([fixed[0],dict(fixed[1],compressor_kw=0.,space_heat_kwh=0.)],
                                    [dict(step(START,END,0.),ventilation_fan_kw=.06)])['default_kwh'],24*.08)

    def test_mixed_history_upgrade_and_locked_inline_include_configured_fan_once(self):
        before = accounting.Accounting(fan_max_w=180.)
        now = START+60
        for at in (START,now):
            states = readings(at,kw_inline=0.)
            states['sensor.vp_current_compressor_frequency'].state='0'
            states[FAN_SPEED] = SimpleNamespace(state='68',attributes={},
                last_reported=states['sensor.vp_priority'].last_reported)
            before.observe(states,at,{}, {})
        data=json.loads(json.dumps(before.dump()))
        self.assertEqual(len(data['daily_usage']['services'][0]),4)
        self.assertEqual(data['daily_usage']['fan_percent'],[68.])
        fan = fan_power_kw(78,180.)
        normal = dict(step(START,END,1.),ventilation_fan_kw=fan)
        inline = dict(step(now,END,1.,aux=.5),ventilation_fan_kw=fan_power_kw(92,180.))
        forecast = {'generated_at':now,'steps':[normal], 'daily_default_cost':reference([normal]),
                    'inline_plan':{'power_steps':plan_costs.power_rows([inline])}}
        for legacy in (False,True):
            if legacy:
                data['daily_usage'].pop('fan_percent')
            restored=accounting.Accounting(fan_max_w=180.)
            restored.restore(data)
            actual=restored.daily_cost(now,forecast,True,True)
            self.assertAlmostEqual(actual['recorded_sek'],(fan if legacy else fan_power_kw(68,180.))*2/60)
            self.assertEqual(actual['smart_fan']['fallback_seconds'],60 if legacy else 0)
            self.assertAlmostEqual(actual['projected_sek'],(24-1/60)*(1.5+fan_power_kw(92,180.))*2)
            self.assertAlmostEqual(actual['comparison']['fan_kwh'],fan*24)
            self.assertAlmostEqual(restored.daily_cost(now,forecast,True,False)['projected_sek'],
                                   (24-1/60)*(1.+fan)*2)
            if legacy:
                restored.merge_day(before)
                self.assertEqual(restored.daily_cost(now,forecast,True,True)['smart_fan']['fallback_seconds'],0)

    def test_reserve_adjustment_uses_only_remaining_heat_and_shared_terminal_rates(self):
        fixed = [step(START,BASE,1.,price=4.),step(BASE,END,0.,price=1.)]
        smart = [step(START,BASE,0.,price=4.),step(BASE,END,1.,price=1.)]
        ref = reference(fixed)
        ref['recovery'].update(price=1.,space_cop=3.)
        result = accounting.Accounting().daily_cost(START,{'generated_at':START,'steps':smart,
            'daily_default_cost':ref},True,False)
        reserve = 30.*(cost.retained(.1/9,1.,0.,12.)-cost.retained(.1/9,1.,12.,12.))
        self.assertAlmostEqual(result['comparison']['reserve_sek'],reserve/3)
        self.assertAlmostEqual(result['default_sek'],48.+reserve/3)
        self.assertAlmostEqual(result['smart_sek'],12.)
        self.assertAlmostEqual(result['comparison']['volume_sek'],0.)

    def test_graph_uses_same_fan_and_inline_totals_as_bill(self):
        readings_at = readings(START, kw_inline=0.)
        readings_at[FAN_SPEED] = SimpleNamespace(state='85',attributes={},
            last_reported=readings_at['sensor.vp_priority'].last_reported)
        normal = dict(step(START,END,1.),ventilation_fan_kw=.085,action='heat')
        inline = dict(normal,inline_kw=.5)
        forecast = {'steps':[normal],'inline_plan':{'power_steps':plan_costs.power_rows([inline])}}
        for allowed in (False,True):
            daily=accounting.Accounting(fan_max_w=160.)
            daily.forecast(forecast,START,allowed)
            daily.observe(readings_at,START,{}, {})
            daily.observe(readings(START+60),START+60,{}, {})
            point=daily.view(START+60)['history'][0]
            self.assertAlmostEqual(point['actual_kw'],50*.0161+fan_power_kw(85,160.))
            self.assertAlmostEqual(point['predicted_kw'],1.085+(.5 if allowed else 0.))
            self.assertAlmostEqual(daily.recorded_today(START,START+60)[0],point['actual_kw']*2/60)

    def test_timing_only_does_not_scale_fan_with_heating_kwh(self):
        daily = accounting.Accounting(fan_max_w=140.)
        daily.observation_day='2026-11-04'
        daily.observations=[(START,BASE,.5,1.)]
        normal = [dict(step(START,BASE,1.,1.),ventilation_fan_kw=.1),
                  dict(step(BASE,END,1.,3.),ventilation_fan_kw=.1)]
        forecast={'generated_at':BASE,'steps':[normal[-1]],'daily_default_cost':reference(normal)}
        result=daily.daily_cost(BASE,forecast,True,False)
        self.assertEqual(result['comparison']['basis'],'timing only')
        self.assertAlmostEqual(result['default_sek'],18*2+12*.1*(1+3))
        self.assertAlmostEqual(result['default_kwh'],18+24*.1)
        self.assertAlmostEqual(result['smart_sek'],6+fan_power_kw(78)*12+1.1*12*3)

    def test_hot_water_uses_predicted_output_and_keeps_fan_separate(self):
        fixed = dict(step(START,END,1.,water=True),dhw_heat_kwh=60.,ventilation_fan_kw=.1)
        smart = dict(fixed,dhw_heat_kwh=48.)
        result=bill([fixed],plan_costs.power_rows([smart]))
        self.assertAlmostEqual(result['default_kwh'],24*.8+2.4)
        self.assertAlmostEqual(result['comparison']['water']['native_cop'],2.5)
        self.assertAlmostEqual(result['comparison']['water']['smart_cop'],2.)
        self.assertAlmostEqual(result['default_raw_sek'],52.8)
        details=result['comparison']
        self.assertAlmostEqual(result['default_raw_sek']+details['volume_sek']+details['reserve_sek'],
                               result['default_sek'])


if __name__=='__main__':
    unittest.main()
