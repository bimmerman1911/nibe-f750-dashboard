"""One-coefficient, observational evaporator-frequency envelope; no setters."""
from statistics import median
from .engine import fresh,number
from .airflow import BS1, FAN_SPEED, FLOW, PRESETS, airflow, measurement, observed_mode, snapshot_at

FLOOR=-16.5  # Owner-observed starting assumption, not a universal firmware limit.
INLET='sensor.vp_exhaust_air_bt20'
EVAP='sensor.vp_evaporator_bt16'
HZ='sensor.vp_current_compressor_frequency'
IDS=(FLOW,INLET,EVAP,HZ,'sensor.vp_priority','sensor.vp_degree_minutes_2',
     'sensor.vp_supply_line_bt61','sensor.vp_calculated_supply_climate_system_1')


def sample(states,now):
    def read(e):
        s=states.get(e);return number(s.state) if fresh(s,now) else None
    volume = measurement(states, now)
    if not volume:
        return None
    flow = volume['flow']
    tin,evap,hz,dm,supply,target=(read(e) for e in (INLET,EVAP,HZ,IDS[5],IDS[6],IDS[7]))
    p=states.get('sensor.vp_priority')
    if not all(fresh(states.get(e),now) for e in IDS[1:]):return None
    if None in (flow,tin,evap,hz,dm,supply,target):return None
    for e in (INLET,EVAP):
        if states[e].attributes.get('unit_of_measurement') not in ('°C','C'):return None
    if not (50<=flow<=500 and 6<=tin<=40 and -30<=evap<=30 and 20<=hz<=150):return None
    if p.state!='Heating':return None
    if any(fresh(states.get(e),now) and any(w in states[e].state.lower() for w in ('defrost','avfrost')) for e in ('sensor.vp_status','sensor.vp_status_compressor')):return None
    hotgas=read('sensor.vp_hot_gas_bt14')
    if hotgas is not None and hotgas>=100:return None
    timestamp=min(states[e].last_reported.timestamp() for e in (volume['entity'],INLET,EVAP,HZ))
    return {'mode':volume['mode'],'time':now,'reported':timestamp,'flow':flow,'tin':tin,'evap':evap,'hz':hz,
            'demand':dm<-100 and target-supply>=.5}


class AirLimit:
    def __init__(self):
        self.samples=[];self.observations=[];self.sustained=None;self.last_airflow=None;self.revision=0
        self.flows = {}
        self.plateaus = {}
    def dump(self):
        return {'version':1,'observations':self.observations[:],'sustained':self.sustained,'last_airflow':self.last_airflow,
                'flows': list(self.flows.values()), 'plateaus': list(self.plateaus.values())}
    def restore(self,data):
        try:
            if not data:return False
            assert data['version']==1 and isinstance(data['observations'],list) and len(data['observations'])<=9
            for r in data['observations']:
                assert isinstance(r,dict)
                assert all(number(r.get(k)) is not None for k in ('time','k','flow','tin','hz'))
                assert r['time']>=0
                assert 0<r['k']<=.2 and 50<=r['flow']<=500 and 6<=r['tin']<=40 and 20<=r['hz']<=150
            sustained=data.get('sustained')
            if sustained is not None:
                assert isinstance(sustained,dict)
                assert all(number(sustained.get(k)) is not None for k in ('time','flow','tin','hz'))
                assert 50<=sustained['flow']<=500 and 6<=sustained['tin']<=40 and 20<=sustained['hz']<=150
            cached=data.get('last_airflow')
            if cached is not None:
                assert isinstance(cached,dict) and number(cached.get('time')) is not None and number(cached.get('flow')) is not None
                assert cached['time']>=0 and 50<=cached['flow']<=500
            else:
                # Upgrade older stores using the latest qualified flow evidence.
                history=data['observations']+([sustained] if sustained else [])
                if history:
                    latest=max(history,key=lambda r:r['time']);cached={'time':latest['time'],'flow':latest['flow']}
            flows = {}
            plateaus = {}
            for row in [*data.get('flows', []), cached]:
                if row is not None:
                    assert isinstance(row, dict) and number(row.get('time')) is not None
                    assert 0 <= row['time'] and 50 <= row['flow'] <= 500
                    assert row.get('mode') in (None, *range(len(PRESETS)))
                    mode = row.get('mode')
                    if mode not in flows or flows[mode]['time'] < row['time']:
                        flows[mode] = dict(row)
            for row in [*data.get('plateaus', []), sustained]:
                if row is not None:
                    assert isinstance(row, dict) and number(row.get('time')) is not None
                    assert 0 <= row['time'] and 50 <= row['flow'] <= 500
                    assert row.get('mode') in (None, *range(len(PRESETS)))
                    assert 6 <= row['tin'] <= 40 and 20 <= row['hz'] <= 150
                    plateaus[row.get('mode')] = dict(row)
            self.flows, self.plateaus = flows, plateaus
            self.last_airflow = max(flows.values(), key=lambda row: row['time'], default=None)
            self.observations=[dict(r) for r in data['observations']];self.sustained=sustained
            return True
        except (KeyError,TypeError,ValueError,AssertionError):return False
    def remember_flow(self, row):
        mode = row.get('mode')
        previous = self.flows.get(mode)
        if previous is None or row['time'] > previous['time']:
            self.flows[mode] = dict(row)
            if not self.last_airflow or row['time'] >= self.last_airflow['time']:
                self.last_airflow = dict(row)
            self.revision += 1

    def remember_plateau(self, row, now):
        def better(old):
            return not old or now - old['time'] > 86400 or row['hz'] > old['hz']
        mode = row.get('mode')
        if better(self.plateaus.get(mode)):
            self.plateaus[mode] = row
            self.revision += 1
        if better(self.sustained):
            self.sustained = row

    def update(self,states,now):
        volume = measurement(states, now)
        if volume and volume['flow'] >= 50:
            self.remember_flow(volume)
        s=sample(states,now)
        if s is None:self.samples=[];return
        if self.samples and s['mode'] != self.samples[-1]['mode']:
            self.samples = []
        if self.samples and s['reported']<=self.samples[-1]['reported']:return
        if self.samples and not 0<s['time']-self.samples[-1]['time']<=180:self.samples=[]
        self.samples.append(s)
        rows=self.samples
        if rows[-1]['time']-rows[0]['time']<600:return
        self.samples=[s]
        span=lambda k:max(r[k] for r in rows)-min(r[k] for r in rows)
        stable=span('hz')<=5 and span('flow')<=min(r['flow'] for r in rows)*.05 and span('tin')<=1.
        if not stable:return
        flow=median(r['flow'] for r in rows);tin=median(r['tin'] for r in rows);hz=median(r['hz'] for r in rows)
        if all(r['demand'] for r in rows):
            self.remember_plateau({'time':now,'flow':flow,'tin':tin,'hz':hz,'mode':s['mode']}, now)
        # A plateau alone is not proof of evaporator limitation. Demand must
        # remain unsatisfied, and the coil must stay close to the assumed floor.
        limited=all(r['demand'] and abs(r['evap']-FLOOR)<=.75 for r in rows) and span('evap')<=.6
        if limited:
            k=hz/(flow*(tin-FLOOR))
            if 0<k<=.2:
                self.observations=(self.observations+[{'time':now,'mode':s['mode'],'k':k,'flow':flow,'tin':tin,'hz':hz}])[-9:]
                self.revision+=1
    def estimate(self,states,now,reported,minimum,*,flow_override=None):
        def value(e):
            s=states.get(e);return number(s.state) if fresh(s,now) else None
        tin = value(INLET)
        if flow_override is None:
            mode = observed_mode(states, now)
            volume = measurement(states, now)
            flow_source = 'Live airflow'
            if not volume and (mode is not None or FAN_SPEED not in states):
                cached = self.flows.get(mode)
                if cached and 0 <= now - cached['time'] <= 7200:
                    volume, flow_source = cached, 'Last valid airflow'
        else:
            mode = next((i for i, (_, flow) in enumerate(PRESETS) if flow == flow_override), None)
            volume = None
        if volume is None and (flow_override is not None or mode is not None):
            flow_source = 'Forecast preset airflow'
            volume = {'flow': flow_override if flow_override is not None else PRESETS[mode][1],
                      'unit': 'm³/h', 'calibration': 'Preset curve'}
        flow = volume['flow'] if volume else None
        flow_age = max(0., now - volume['time']) if volume and 'time' in volume else None
        explicit_low = flow is not None and flow < 50
        if states.get(INLET) and states[INLET].attributes.get('unit_of_measurement') not in ('°C','C'):tin=None
        recent=[r for r in self.observations if 0<=now-r['time']<=14*86400]
        usable=flow is not None and tin is not None and 50<=flow<=500 and 6<=tin<=40
        k=median(r['k'] for r in recent) if recent else None
        known_mode = mode is not None or FAN_SPEED not in states
        sustained = self.plateaus.get(mode) if known_mode else None
        if not sustained or not 0 <= now - sustained['time'] <= 14*86400:
            # A different preset can provide a conservative bound only when
            # we have an airflow for scaling it to this operating point.
            same_mode = known_mode and self.sustained and self.sustained.get('mode') == mode
            sustained = self.sustained if flow is not None or same_mode else None
        sustained_age = now - sustained['time'] if sustained else None
        sustained_cap = None
        # Keep the observed speed as evidence of achievable operation. Derate
        # it for colder air or lower airflow without extrapolating it upwards.
        if not explicit_low and sustained_age is not None and 0 <= sustained_age <= 14*86400:
            scale = min(1., flow / sustained['flow']) if flow is not None and 50 <= flow <= 500 else 1.
            if tin is not None and 6 <= tin <= 40:
                scale *= min(1., (tin - FLOOR) / (sustained['tin'] - FLOOR))
            sustained_cap = min(reported, sustained['hz'] * scale)
        if usable and k is not None:
            cap=min(reported,.95*k*flow*(tin-(FLOOR+.5)))
            source='Calibrated evaporator limit'
            if sustained_cap is not None and sustained_age <= 86400 and sustained_cap > cap:
                cap = sustained_cap
                source = 'Recent sustained space heating'
        elif sustained_cap is not None:
            cap = sustained_cap
            source = 'Provisional sustained observation'
        else:
            cap=None;source='Awaiting qualified capacity evidence'
        return {'source':source,'calibrated':usable and k is not None,'coefficient':k,
                'observations':len(recent),'floor_assumption_c':FLOOR,'floor_margin_c':.5,
                'frequency_margin':.95,'airflow_m3h':flow,'inlet_c':tin,
                'airflow_source':flow_source if flow is not None else 'Unavailable','airflow_age_seconds':flow_age if flow is not None else None,
                'airflow_mode': mode, 'airflow_entity': (volume or {}).get('entity'),
                'airflow_unit': (volume or {}).get('unit'), 'airflow_calibration': (volume or {}).get('calibration'),
                'reported_max_hz':reported,'effective_max_hz':max(0.,cap) if cap is not None else None}

    def operating_limit(self, states, now, reported, hz):
        """Bound the observed load by a ceiling achievable at this airflow."""
        if reported is None or not 20 <= reported <= 150:
            return None
        estimate = self.estimate(states, now, reported, 20.)
        cap = estimate['effective_max_hz']
        if cap is None or cap < 20 or estimate['airflow_source'] != 'Live airflow':
            return reported
        # A sustained observation can lag a rising compressor. Never turn
        # operation above yesterday's plateau into more than 100% load.
        return min(reported, max(hz, cap))


def replay(recorded,start,end):
    """Use recorded changes only while a recent event establishes coverage."""
    from datetime import datetime,timezone
    learner=AirLimit();events=[]
    for entity,rows in recorded.items():
        for s in rows:events.append((max(start,s.last_updated.timestamp()),entity,s))
    events.sort(key=lambda row:row[0]);i=0;current={};last=None
    for cursor in range(int(start),int(end)+1,60):
        while i<len(events) and events[i][0]<=cursor:
            stamp,e,s=events[i];current[e]=s;last=stamp;i+=1
        if last is not None and cursor-last<=180:
            snapshot=snapshot_at(current,datetime.fromtimestamp(cursor,timezone.utc))
            learner.update(snapshot,cursor)
        else:learner.samples=[]
    return learner.dump()


async def backfill(hass,now):
    from datetime import datetime,timezone
    from functools import partial
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.history import get_significant_states
    entities=list(IDS)+[FAN_SPEED,BS1,'sensor.vp_status','sensor.vp_status_compressor','sensor.vp_hot_gas_bt14']
    start=now-48*3600
    recorded=await get_instance(hass).async_add_executor_job(partial(get_significant_states,hass,
        datetime.fromtimestamp(start,timezone.utc),datetime.fromtimestamp(now,timezone.utc),
        entity_ids=entities,include_start_time_state=True,significant_changes_only=False,minimal_response=False,no_attributes=False))
    return await hass.async_add_executor_job(replay,recorded,start,now)
