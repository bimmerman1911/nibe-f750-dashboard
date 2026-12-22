"""Recorded 15-minute power/cost history and a labelled thermostat counterfactual."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import math
from .engine import fresh, number, ROOM1, ROOM2, PRICE, PRIORITY
from .airflow import PRESETS, fan_percent, fan_power_kw, observed_mode
from .economics import electricity_kwh, interval_kwh
from .space_heat import compressor_kw as power
from .building import AIR_HEAT
from .cost_comparison import compare
from .predictive import DEFAULTS, background_gain, thermal_step, prices
from .adaptive import filtered_heat
from .plan_costs import DailyReference, day_bounds, merge_usage, normalize_usage, power_steps, usage


def quarter_parts(start, end):
    quarter = math.floor(start / 900) * 900
    while quarter < end:
        yield quarter, max(start, quarter), min(end, quarter + 900)
        quarter += 900


def published_prices(state):
    attrs = state.attributes if state else {}
    today = attrs.get('raw_today')
    if not today:
        return []
    tomorrow = attrs.get('raw_tomorrow') if attrs.get('tomorrow_valid') is not False else []
    try:
        return prices([*today, *(tomorrow or [])], attrs.get('unit_of_measurement'))
    except (ValueError, KeyError, TypeError):
        return []


class Accounting:
    def __init__(self, timezone_name='Europe/Stockholm', fan_max_w=None):
        self.zone=ZoneInfo(timezone_name)
        self.fan_max_w=fan_max_w
        self.bins={}
        self.days={}
        self.previous=None
        self.reference=None
        self.daily_reference=DailyReference()
        self.observation_day = None
        self.observations = []
        self.revision=0
        self.history_checked=False

    def restore(self, data):
        if isinstance(data,dict) and data.get('version')==1:
            self.bins={int(k):v for k,v in data.get('bins',{}).items()}
            self.days=data.get('days',{})
            self.history_checked=data.get('history_checked',False)
            self.daily_reference.restore(data.get('daily_reference'))
            daily_usage = data.get('daily_usage') or {}
            self.observation_day = daily_usage.get('day')
            details = daily_usage.get('services', [])
            speeds = daily_usage.get('fan_percent', [])
            rows = daily_usage.get('observations', [])
            self.observations = normalize_usage(
                tuple(row) + (tuple(details[i]) if len(details) == len(rows) else ())
                + ((speeds[i],) if len(speeds) == len(rows) and speeds[i] is not None else ())
                for i, row in enumerate(rows))
        # Do not bridge unobserved downtime or claim a continuous reference run.
        self.previous=self.reference=None

    def dump(self):
        return {'version':1,'bins':{str(k):v for k,v in self.bins.items()},'days':self.days,
                'history_checked':self.history_checked,'daily_reference':self.daily_reference.dump(),
                # Preserve the four-column bill for upgrades and rollback.
                'daily_usage': {'day': self.observation_day, 'observations': [r[:4] for r in self.observations],
                                'services': [r[4:8] for r in self.observations],
                                'fan_percent': [r[8] if len(r) > 8 else None for r in self.observations]}}

    def forecast(self, result, now, inline_allowed=False):
        estimates = {}
        for part in (result.get('inline_plan') or {}).get('activity', []):
            for quarter, start, end in quarter_parts(part['start'], part['end']):
                estimates.setdefault(quarter, []).append({**part, 'start': start, 'end': end})
        predicted = {}
        for step in power_steps(result, inline_allowed):
            if any(not isinstance(step.get(k), (int, float)) or not math.isfinite(step[k])
                   for k in ('start', 'end', 'compressor_kw', 'inline_kw', 'price')):
                continue
            if step['end'] <= step['start']:
                continue
            events = step.get('activity')
            if not isinstance(events, list):
                events = [{k: step.get(k) for k in ('start', 'end', 'action', 'inline_kw')}]
            for quarter, start, end in quarter_parts(step['start'], step['end']):
                if quarter < now - 43200 or quarter > now + 86400:
                    continue
                block = predicted.setdefault(quarter, {'seconds': 0., 'power_seconds': 0.,
                                                       'inline_seconds': 0., 'activity': []})
                seconds = end - start
                block['seconds'] += seconds
                block['power_seconds'] += interval_kwh(step, seconds / 3600.) * 3600.
                block['inline_seconds'] += step['inline_kw'] * seconds
                block.update(price=step['price'], action=step.get('action'))
                for event in events:
                    a, b = max(start, event['start']), min(end, event['end'])
                    if a < b:
                        block['activity'].append({**event, 'start': a, 'end': b})
        for quarter, block in predicted.items():
            row = self.bins.setdefault(quarter, {})
            # Once an interval has begun, preserve its as-issued prediction.
            if quarter > now or 'predicted_kw' not in row:
                row.update(predicted_kw=block['power_seconds'] / block['seconds'], price=block['price'],
                           inline_kw=block['inline_seconds'] / block['seconds'], action=block['action'],
                           activity=block['activity'], issued_at=result.get('generated_at', now),
                           inline_estimate=estimates.get(quarter))
        self.revision+=1

    def observe(self, states, now, learned, forecast, tariffs=None, *, measured_heat=None):
        if self.previous and now < self.previous['time']:
            return
        def value(e):
            s=states.get(e)
            return number(s.state) if fresh(s,now) else None
        hz=value('sensor.vp_current_compressor_frequency')
        bt12=value('sensor.vp_condenser_bt12')
        inline=value('sensor.vp_power_internal_add_heat')
        kw=None
        if hz is not None and 0<=hz<=150 and inline is not None and inline>=0 and (hz==0 or (bt12 is not None and -30<=bt12<=100)):
            kw=(power(hz,bt12) if hz else 0)+inline
            if not 0<=kw<=20:
                kw=None
        price=value(PRICE)
        if price is not None:
            unit=states[PRICE].attributes.get('unit_of_measurement','').lower().replace(' ','')
            scale={'sek/kwh':1,'sek/mwh':.001,'öre/kwh':.01,'ore/kwh':.01}.get(unit)
            price=price*scale if scale is not None else None
        if price is None and 0<=now-forecast.get('generated_at',0)<=1200:
            slot=next((s for s in forecast.get('steps',[]) if s['start']<=now<s['end']),None)
            price=number(slot.get('price')) if slot else None
        published = tariffs if tariffs is not None else published_prices(states.get(PRICE))
        limit=states.get('select.vp_set_max_electrical_add')
        try:
            auxiliary=max(0.,min(6.5,float(limit.state.lower().replace('kw','').strip()))) if fresh(limit,now) else None
        except (ValueError,AttributeError):
            auxiliary=None
        blocked=states.get('sensor.vp_int_elec_add_heat')
        if blocked and blocked.state=='Blocked':
            auxiliary=0.
        r1,r2,outside,top,bottom,maximum=(value(e) for e in (ROOM1,ROOM2,'sensor.vp_current_outd_temp_bt1',
            'sensor.vp_hot_water_top_bt7','sensor.vp_hot_water_charging_bt6','sensor.vp_max_compressor_frequency'))
        minimum=value('sensor.vp_min_compressor_frequency') or 20.
        current={'time':now,'kw':kw,'price':price,'outside':outside,'room':(r1+r2)/2 if r1 is not None and r2 is not None else None,
                 'tank':(top+bottom)/2 if top is not None and bottom is not None else None,'max_hz':maximum,'min_hz':minimum,'auxiliary':auxiliary}
        priority = states.get(PRIORITY)
        mode = priority.state if fresh(priority, now) else None
        water = mode == 'Hot water' if mode in ('Heating', 'Hot water', 'Off') else None
        cop = None
        if (measured_heat and measured_heat.heat and measured_heat.electric_kw
                and not measured_heat.defrost and not measured_heat.dhw):
            cop = measured_heat.heat / measured_heat.electric_kw
        fan = observed_mode(states, now)
        ventilation = 0.
        if fan and current['room'] is not None and outside is not None:
            ventilation = AIR_HEAT * (PRESETS[fan][1] - PRESETS[0][1]) * (current['room'] - outside)
        current['service'] = (water, inline, cop, ventilation)
        percent = fan_percent(states, now)
        current['fan_kw'] = fan_power_kw(percent, self.fan_max_w) if self.fan_max_w is not None else 0.
        if percent is not None:
            current['service'] += (percent,)
        prev=self.previous;self.previous=current
        if prev is None or not 0<now-prev['time']<=180:
            self.reference=None
            self._prune(now)
            return
        # Integrate held observations over measured time, splitting quarter-hours
        # (and therefore local midnight) exactly. Missing data is not zero load.
        cursor=prev['time']
        while cursor<now:
            end=min(now,(math.floor(cursor/900)+1)*900)
            seconds=end-cursor;dt=seconds/3600
            start=math.floor(cursor/900)*900
            row=self.bins.setdefault(start,{})
            known=next((p for p in published if p['start']<=cursor<p['end']),None)
            if known is None and 0<=now-forecast.get('generated_at',0)<=1200:
                known=next((p for p in forecast.get('steps',[]) if p['start']<=cursor<p['end']),None)
            tariff=number(known.get('price')) if known else prev['price']
            if tariff is not None:
                row['price']=tariff
            if prev['kw'] is not None:
                row['observed_start']=min(cursor,row.get('observed_start',cursor))
                # The chart shows total power. Keep the underlying bill separate
                # so Recorder can recover missing fan speeds after an upgrade.
                row['energy']=row.get('energy',0)+electricity_kwh(prev['kw']*dt,prev['fan_kw'],dt)
                row['seconds']=row.get('seconds',0)+seconds
            baseline=self._baseline(prev,dt,learned,datetime.fromtimestamp(cursor,self.zone).hour)
            # Compare costs on identical covered intervals only.
            if prev['kw'] is not None and tariff is not None:
                date=datetime.fromtimestamp(cursor,self.zone).date().isoformat()
                if self.observation_day != date:
                    self.observation_day, self.observations = date, []
                self.observations.append((cursor, end, prev['kw'], tariff, *prev['service']))
                day=self.days.setdefault(date,{'actual':0.,'baseline':0.,'seconds':0.,'baseline_seconds':0.})
                day['actual']+=prev['kw']*dt*tariff
                day['seconds']+=seconds
                if baseline is not None:
                    day['baseline']+=baseline*dt*tariff
                    day['baseline_seconds']+=seconds
            cursor=end
        self.revision+=1
        self._prune(now)

    def _baseline(self, sample, dt, learned, hour):
        if any(sample[k] is None for k in ('outside','room','tank','max_hz','auxiliary')):
            self.reference=None
            return None
        if not (5<=sample['room']<=35 and 10<=sample['tank']<=80 and -50<=sample['outside']<=50
                and 0<sample['min_hz']<=sample['max_hz']<=150):
            self.reference=None
            return None
        m={**DEFAULTS,**learned}
        if self.reference is None:
            self.reference={'room':sample['room'],'tank':sample['tank'],'heat':m.get('initial_heat_kw',0.),'charging':False}
        r=self.reference
        if r['tank']<m['tank_target_c']:
            r['charging']=True
        if r['tank']>=m['tank_max_c']-.1:
            r['charging']=False
        extra=0.
        if r['charging']:
            qh=0.;qw=min(m['dhw_heat_kw'],max(0.,(m['tank_max_c']-r['tank'])*m['tank_capacity_kwh_per_k']/dt))
            fraction=qw/m['dhw_heat_kw'];bt12=55
            if r['tank']<m['tank_min_c']:
                extra=min(sample['auxiliary'],max(0.,(m['tank_target_c']-r['tank'])*m['tank_capacity_kwh_per_k']-m['dhw_heat_kw']))
                qw+=extra
        else:
            # Ordinary fixed 20°C thermostat, with no price anticipation.
            load=m['heat_loss_kw_per_k']*(20-sample['outside'])-background_gain(m, hour)+(20-r['room'])*m['thermal_capacity_kwh_per_k']/2
            qh=min(m['compressor_heat_kw'],max(0.,load)) if r['room']<20.2 else 0.
            if qh>0:
                qh=max(qh,m['compressor_heat_kw']*sample['min_hz']/sample['max_hz'])
            qw=0.;fraction=qh/m['compressor_heat_kw'];bt12=38
            if r['room']<19.8:
                extra=min(sample['auxiliary'],max(0.,load-m['compressor_heat_kw']))
                qh+=extra
        hz=sample['max_hz']*min(1.,fraction)
        r['heat'],delivered=filtered_heat(r['heat'],qh,dt,m.get('heating_lag_hours',0.))
        draw=m.get('dhw_profile',[m['dhw_draw_kw']]*24)[hour]
        r['room'],r['tank']=thermal_step(r['room'],r['tank'],sample['outside'],dt,delivered,qw,m,draw,hour=hour)
        return power(hz,bt12)+extra

    def _prune(self, now):
        self.bins={k:v for k,v in self.bins.items() if now-14*86400<=k<=now+86400}
        oldest=(datetime.fromtimestamp(now,self.zone).date()-timedelta(days=14)).isoformat()
        self.days={k:v for k,v in self.days.items() if k>=oldest}

    def merge_history(self, old, cutoff):
        for t, historical in old.bins.items():
            if t>cutoff:
                continue
            current=self.bins.get(t,{})
            merged={**historical,**current}
            if t<=cutoff and 'predicted_kw' in historical:
                for key in ('predicted_kw','inline_kw','issued_at','action','activity','inline_estimate'):
                    merged[key]=historical.get(key)
            for key in ('energy','seconds'):
                if key in historical or key in current:
                    merged[key]=historical.get(key,0)+current.get(key,0)
            self.bins[t]=merged
        for date,day in old.days.items():
            current=self.days.get(date,{'actual':0.,'baseline':0.,'seconds':0.,'baseline_seconds':0.})
            self.days[date]={key:current[key]+day[key] for key in current}
        self.merge_day(old)
        self.history_checked=True
        self.revision+=1

    def merge_day(self, old):
        self.daily_reference.merge(old.daily_reference)
        if old.observation_day is None:
            return
        # A live sample already owns the interval up to the next tick, even
        # though that interval hasn't been appended to observations yet.
        cutoff = self.previous['time'] if self.previous else None
        recovered = normalize_usage(old.observations, cutoff)
        if not recovered:
            return
        if self.observation_day is None or old.observation_day > self.observation_day:
            self.observation_day, self.observations = old.observation_day, recovered
        elif self.observation_day == old.observation_day:
            self.observations = merge_usage(self.observations, recovered)

    def _recorded_totals(self, start, cutoff, include_fan=False):
        """Use the same intervals for the bill, its coverage and the comparison."""
        date = datetime.fromtimestamp(start, self.zone).date().isoformat()
        rows = self.observations if self.observation_day == date else []
        fan = {'kwh': 0., 'sek': 0., 'fallback_seconds': 0.}
        if rows or cutoff <= start:
            cost = covered = energy = 0.
            for a, b, kw, price, *detail in rows:
                seconds = min(cutoff, b) - max(start, a)
                if seconds > 0 and kw >= 0 and math.isfinite(kw) and math.isfinite(price):
                    fan_kw = 0.
                    if self.fan_max_w is not None or include_fan:
                        speed = detail[4] if len(detail) > 4 else None
                        fan_kw = fan_power_kw(speed, self.fan_max_w or 140.)
                        fan['kwh'] += fan_kw * seconds / 3600.
                        fan['sek'] += fan_kw * seconds / 3600. * price
                        if speed is None:
                            fan['fallback_seconds'] += seconds
                    kwh = electricity_kwh(seconds / 3600. * kw, fan_kw, seconds / 3600.)
                    cost += kwh * price
                    energy += kwh
                    covered += seconds
            return cost if covered else None, covered, energy, rows, fan
        # Legacy summaries can still supply the Smart bill but lack kWh.
        observed = self.days.get(date, {})
        past = min(cutoff - start, observed.get('seconds', 0.))
        actual = observed.get('actual') if past > 0 else None
        return actual, past, None, [], fan

    def recorded_today(self, start, cutoff):
        actual, past, energy, _, _ = self._recorded_totals(start, cutoff)
        # Request Recorder history even if a legacy SEK summary covers the day.
        return actual, past if energy is not None else 0.

    def daily_cost(self, now, forecast, active, inline_allowed):
        start, end = day_bounds(now, self.zone)
        cutoff = min(now, max(start, self.previous['time'])) if self.previous else now
        steps = []
        if active and -5 <= now - forecast.get('generated_at', 0) <= 1200:
            steps = power_steps(forecast, inline_allowed)
        projected = usage(steps, cutoff, end)
        actual, past, observed, recorded, fan = self._recorded_totals(
            start, cutoff, any('ventilation_fan_kw' in row for row in steps))
        fan['kwh'] += projected['fan_kwh']
        fan['sek'] += projected['fan_sek']
        future = projected['sek']
        reference = forecast.get('daily_default_cost') or {}
        if reference.get('day') != start:
            reference = {}
        smart = None if actual is None and future is None else (actual or 0.) + (future or 0.)
        future_partial = projected['seconds'] < end - cutoff - 1.
        history_partial = past < cutoff - start - 1.
        smart_partial = history_partial or future_partial
        default_partial = reference.get('seconds', 0.) < end - start - 1.
        raw = reference.get('sek')
        # A raw simulation is not an alternative price for a partial day.
        # Require a full, non-overlapping electricity ledger including kWh.
        match = smart_kwh = None
        if history_partial or observed is None:
            reason = 'Incomplete history'
        elif future_partial:
            reason = 'Incomplete plan'
        else:
            smart_kwh = observed + projected['kwh']
            reason = forecast.get('daily_default_reason') or 'Waiting for Default'
            if raw is not None and not default_partial:
                match = compare(reference, steps, recorded, start, cutoff, end, smart_kwh, smart, fan)
                reason = None if match else 'No comparable usage'
        return {'start': start, 'end': end, 'smart_sek': smart, 'smart_kwh': smart_kwh,
                'recorded_sek': actual, 'projected_sek': future, 'smart_fan': fan,
                'default_sek': match['sek'] if match else None, 'default_kwh': match['kwh'] if match else None,
                'default_raw_sek': raw, 'default_raw_kwh': reference.get('kwh'),
                'comparison': match, 'comparison_reason': reason,
                'smart_partial': smart_partial, 'default_partial': default_partial}

    def view(self, now):
        today=datetime.fromtimestamp(now,self.zone).date()
        monday=today-timedelta(days=today.weekday())
        week=[]
        for i in range(7):
            date=monday+timedelta(days=i)
            data=self.days.get(date.isoformat()) if date<=today else None
            week.append({'date':date.isoformat(),'actual':data['actual'] if data else None,
                         'baseline':data['baseline'] if data and data.get('baseline_seconds',0)>=data['seconds']-1e-6 else None,'covered_hours':data['seconds']/3600 if data else 0.})
        history=[{'start':t,'end':t+900,'price':v.get('price'),'predicted_kw':v.get('predicted_kw'),'inline_kw':v.get('inline_kw'),
                  'actual_kw':v['energy']/(v['seconds']/3600) if v.get('seconds') else None,
                  'action':v.get('action'),'activity':v.get('activity'),'inline_estimate':v.get('inline_estimate'),
                  'covered_seconds':v.get('seconds',0)}
                 for t,v in sorted(self.bins.items()) if now-44100<=t<=now+43200]
        return {'updated_at':now,'history':history,'week':week,'timezone':str(self.zone),'currency':'SEK',
                'basis':'Daily costs and new power samples include compressor, inline and estimated fan electricity. Weekly legacy totals exclude the fan. Missing data stays blank.'}
