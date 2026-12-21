"""Daily paired heat and price checks against known bills."""
from datetime import datetime
import json
import unittest

from accounting_test import BASE, readings, history
from types import SimpleNamespace
from _nibe_test import accounting, cost_comparison as cost, plan_costs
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
            'recovery':{'space_cop':2.5,'tank_cop':2.}, 'reserve':steps[-1].get('reserve')}


def bill(native, smart, start=START, end=END):
    return accounting.Accounting().daily_cost(start, {
        'generated_at':start, 'steps':smart,
        'daily_default_cost':reference(native,start,end)}, True, False)


class ComparisonTests(unittest.TestCase):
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
        for unsupported in ('smart','native'):
            a = step(START,END,1.,cop=3.,support=float(unsupported!='native'))
            b = step(START,END,1.,cop=2.,support=float(unsupported!='smart'))
            self.assertAlmostEqual(bill([a],[b])['default_sek'],48.)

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
            self.assertIsNone(a.daily_cost(t,forecast,active,False)['default_sek'])
        forecast['daily_default_cost']['seconds']-=120.
        self.assertIsNone(a.daily_cost(BASE,forecast,True,False)['default_sek'])
        forecast['daily_default_cost']['seconds']+=120.
        a.observations[0] = (START+600,*a.observations[0][1:])
        partial=a.daily_cost(BASE,forecast,True,False)
        self.assertTrue(partial['smart_partial'])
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
        curve=HeatingCurve(0.,34.,.6,1.6,30,6.,True)
        plan=joint.native_curve_plan(slots,states,START,MODEL,{},20.,84.,curve,None,None)
        self.assertTrue(any(row['action']=='dhw' for row in plan['steps']))
        self.assertTrue(any(row['action']=='heat' for row in plan['steps']))
        result=bill(plan['steps'],plan_costs.power_rows(plan['steps']))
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

    def test_only_paired_cycle_evidence_can_change_the_cop(self):
        a = step(START,END,1.,cop=3.,support=.5)
        b = step(START,END,1.,cop=2.,support=.25)
        b['space_heat_kwh'] = 100.  # unsupported output must not enter the comparison
        result = bill([a],[b])
        self.assertEqual(result['comparison']['space']['paired_cop_support'],.25)
        self.assertAlmostEqual(result['default_sek'],48.*2.375/2.625)
        self.assertAlmostEqual(bill([a],[a])['default_sek'],48.)


if __name__=='__main__':
    unittest.main()
