"""Optional Recorder reconstruction. Runs outside the HA event loop."""
from datetime import datetime, timedelta, timezone
from functools import partial
from .accounting import Accounting, published_prices
from .airflow import BS1, FAN_SPEED, snapshot_at
from .building import reading
from .engine import C1, PRICE, TELEMETRY
from .native_curve import CURVE_NUMBER
from .plan_costs import REFERENCE_ENTITIES, day_bounds


def replay(recorded, start, end, zone, model, daily_only=False, offset_attributes=None, tariffs=None):
    result=Accounting(zone, model.get('ventilation_fan_power_w'))
    events=[]
    for entity,states in recorded.items():
        for state in states:
            events.append((max(start,state.last_updated.timestamp()),entity,state))
    events.sort(key=lambda e:e[0])
    current={};index=0;last_activity=None
    cursor=start
    while cursor<=end:
        while index<len(events) and events[index][0]<=cursor:
            time,entity,state=events[index]
            current[entity]=state
            last_activity=time
            forecast=state.attributes.get('forecast')
            if not daily_only and isinstance(forecast,dict) and forecast.get('steps'):
                result.forecast(forecast,time)
            index+=1
        # Recorder records changes, not every unchanged poll. A recorded telemetry
        # heartbeat or recent state event supplies coverage; unavailable/restored
        # values remain invalid. Never extrapolate through a long recording gap.
        if last_activity is not None and cursor-last_activity<=600:
            snapshot = snapshot_at(current, datetime.fromtimestamp(cursor,timezone.utc))
            if C1 in snapshot and offset_attributes:
                snapshot[C1].attributes = {**offset_attributes, **snapshot[C1].attributes}
            result.daily_reference.observe(snapshot, cursor, result.zone)
            result.observe(snapshot, cursor, model, {}, tariffs, measured_heat=reading(snapshot, cursor))
        else:
            result.previous=result.reference=None
        if cursor==end:
            break
        cursor=min(end,cursor+60)
    result.history_checked=True
    return result


async def backfill(hass, cutoff, zone, model, now=None, daily_only=False):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.history import get_significant_states
    from homeassistant.helpers import entity_registry as er
    local=datetime.fromtimestamp(now or cutoff,Accounting(zone).zone)
    monday=(local-timedelta(days=local.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    start=(day_bounds(cutoff, local.tzinfo)[0] if daily_only
           else min(monday.timestamp(), (now or cutoff)-43200))
    if cutoff<=start:
        return Accounting(zone)
    registry=er.async_get(hass)
    control = hass.states.get(C1)
    # Recorder can omit the number's actuator bounds. Use the same entity's
    # current metadata to replay a recorded midnight offset in that case.
    offset_attributes = {k: control.attributes[k] for k in ('min', 'max', 'step')
                         if control and k in control.attributes}
    tariffs = (published_prices(hass.states.get(PRICE)) or None) if daily_only else None
    own=[e.entity_id for e in registry.entities.values() if e.platform=='nibe_f750' and e.unique_id in
         ('nibe_f750_forecast','nibe_f750_telemetry')]
    entities=list(set(TELEMETRY)|set(REFERENCE_ENTITIES)|set(own)|{CURVE_NUMBER}|
                  {BS1, FAN_SPEED, 'sensor.vp_extract_air_bt21', 'sensor.vp_exhaust_air_bt20',
                   'sensor.nibe_heating_forecast','sensor.nibe_control_telemetry'})
    recorder=get_instance(hass)
    recorded=await recorder.async_add_executor_job(partial(get_significant_states,hass,
        datetime.fromtimestamp(start,timezone.utc),datetime.fromtimestamp(cutoff,timezone.utc),
        entity_ids=entities,include_start_time_state=True,significant_changes_only=False,
        minimal_response=False,no_attributes=False))
    return await hass.async_add_executor_job(replay, recorded, start, cutoff, zone, model,
                                            daily_only, offset_attributes, tariffs)
