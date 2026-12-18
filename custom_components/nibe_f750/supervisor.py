"""Translate the current planned interval into native, bounded control targets."""
from .engine import C1, ROOM1, ROOM2, fresh, number, offset_levels
from .dhw import charging_now, policy, tank_temperature


def recovery_on_track(forecast, rooms, now, minimum):
    """Use the costed recovery unless the live rooms fall behind its trajectory."""
    planning = forecast.get('planning', {})
    initial = planning.get('initial_state', {}).get('rooms')
    if not forecast.get('recovery_plan') or not planning.get('recovery_limits') or not initial:
        return False
    deadline = planning.get('recovery_deadline')
    if deadline is not None and now >= deadline and min(rooms) < minimum:
        return False
    before = initial
    previous_time = forecast['generated_at']
    for step in forecast['steps']:
        after = (step.get('room1'), step.get('room2'))
        if None in after or step['end'] <= previous_time:
            return False
        if now < step['end']:
            fraction = max(0., (now - previous_time) / (step['end'] - previous_time))
            return all(actual >= minimum or (start < minimum and actual >= a + fraction * (b-a) - .10)
                       for actual, start, a, b in zip(rooms, initial, before, after))
        before, previous_time = after, step['end']
    return False


def request(forecast, states, now, model):
    generated = forecast.get('generated_at') if forecast else None
    if generated is None or not 0 <= now-generated <= 1200:
        return None
    steps=forecast.get('steps') or []
    source=forecast.get('commands') or steps
    current=next((s for s in source if s['start'] <= now < s['end']),None)
    if current is None:
        return None
    rooms=[number(states[e].state) if fresh(states.get(e),now) else None for e in (ROOM1,ROOM2)]
    tank_ids=('sensor.vp_hot_water_top_bt7','sensor.vp_hot_water_charging_bt6')
    water=[number(states[e].state) if fresh(states.get(e),now) else None for e in tank_ids]
    if any(v is None for v in rooms+water):
        return None
    tank=sum(water)/2
    lo,hi,target=(model[k] for k in ('room_min_c','room_max_c','room_target_c'))
    offset=number(current.get('offset'))
    if offset is None:
        return None
    degree=states.get('sensor.vp_degree_minutes_2')
    if not fresh(degree,now) or number(degree.state) is None:
        return None
    current_offset=number(states[C1].state) if fresh(states.get(C1),now) else None
    if current_offset is None:
        return None
    if current.get('locked') and now<current['end']:
        return {'offset_c1':offset,'target_c':target,'dhw':current['dhw_mode'],
                'dhw_reason':'Holding actual settings until the planned write window',
                'dhw_action':'Held','dhw_morning_override':model.get('dhw_morning_pending',False),
                'action':current['action'],'reason':'Waiting for the next permitted command window',
                'mode':'Adaptive','generated_at':now,'locked':True,'hold_until':current['end']}
    # Reconcile a cached plan with actual settings and current room comfort.
    increment=number(states[C1].attributes.get('step')) or 1.
    override = None
    if min(rooms)<lo and max(rooms)<=hi and not recovery_on_track(forecast, rooms, now, lo):
        if offset < current_offset + increment:
            override = 'Measured room below recovery trajectory'
        offset=max(offset,current_offset+increment)
    elif max(rooms)>hi:
        if offset > current_offset - increment:
            override = 'Measured room above maximum'
        offset=min(offset,current_offset-increment)
    levels=offset_levels(states[C1])
    if not levels:
        return None
    offset=min(levels,key=lambda v:abs(v-offset))
    desired=target
    reason=current.get('reason') or forecast.get('message') or 'Optimising heating offset from prices, weather and delayed heat response'
    decision=policy(tank,charging_now(states,now),current.get('dhw_mode')=='Normal' if 'dhw_mode' in current else current['action']=='dhw',now,model,allow_pause=bool(forecast.get('planner')=='joint' and current.get('economic_pause')))
    if decision['dhw']=='Normal':
        reason=decision['dhw_reason']
    return {'offset_c1':offset,'target_c':round(desired,2),**decision,'action':current['action'],
            **({'room_override': override} if override and offset != number(current.get('offset')) else {}),
            'reason':reason,'mode':'Adaptive','generated_at':now,
            'protect_heating_capacity':bool(current.get('protect_heating_capacity') and max(rooms)<=hi),
            'confirm_capacity_balance':bool(current.get('capacity_balance'))}


def dhw_request(forecast, states, now, model):
    """Recheck the tank reserve without requiring room or heating telemetry."""
    water = tank_temperature(states, now)
    if water is None:
        return None
    stamp = forecast.get('generated_at')
    current = None
    if forecast.get('planner') == 'dhw' and stamp is not None and 0 <= now - stamp <= 1200:
        current = next((command for command in forecast['commands'] if command['start'] <= now < command['end']), None)
    if current and current.get('locked'):
        return {'dhw': current['dhw_mode'], 'dhw_reason': 'Holding hot-water mode until the planned write window',
                'dhw_action': 'Held', 'dhw_morning_override': model.get('dhw_morning_pending', False),
                'action': current['action'], 'mode': 'Adaptive', 'locked': True, 'hold_until': current['end']}
    decision = policy(water, charging_now(states, now), current is None or current['dhw_mode'] == 'Normal',
                      now, model, allow_pause=bool(current and current['economic_pause']))
    return {**decision, 'action': current['action'] if current else 'dhw',
            'mode': 'Adaptive' if current else 'Hot-water fallback'}
