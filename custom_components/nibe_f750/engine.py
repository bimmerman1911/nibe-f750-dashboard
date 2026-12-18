"""Control policy. No Home Assistant imports or cloud access."""
import math
from .coordination import COMMIT_SECONDS, committed_offset, compressor_only_supply_target, sustaining_supply_target
from .temporary_heat import NO_HEAT, cooler_room_needs_heat, limit_offset_drop

C1 = 'number.vp_heating_offset_climate_system_1'
C2 = 'number.vp_heating_offset_climate_system_2'
ROOM1 = 'sensor.ovanvaning_temperature'
ROOM2 = 'sensor.nedervaning_temperature'
SUPPLY = 'sensor.vp_supply_line_bt61'
REQUIRED = 'sensor.vp_calculated_supply_climate_system_1'
C2_SUPPLY = 'sensor.vp_supply_line_ep21_bt2'
C2_REQUIRED = 'sensor.vp_calculated_supply_climate_system_2'
# C1's calculated target drives the primary supply-error/degree-minute model.
# C2's target belongs to its ECS mixing valve, never a second compressor demand.
PRIORITY = 'sensor.vp_priority'
PRICE = 'sensor.nordpool_kwh_se3_sek_3_10_025'
DHW = 'select.vp_comfort_mode'
HEATING_OFF_OFFSET = -10.
REQUIRED_READINGS = (ROOM1, ROOM2, C1, C2)
TELEMETRY = (*REQUIRED_READINGS, SUPPLY, REQUIRED, PRIORITY, PRICE, DHW,
 'sensor.vp_return_line_bt62', 'sensor.vp_supply_line_ep21_bt2', 'sensor.vp_return_line_ep21_bt3',
 'sensor.vp_calculated_supply_climate_system_2', 'sensor.vp_degree_minutes_2',
 'sensor.vp_current_outd_temp_bt1', 'sensor.vp_average_outdoor_temp_bt1',
 'sensor.vp_current_compressor_frequency', 'sensor.vp_min_compressor_frequency',
 'sensor.vp_max_compressor_frequency', 'sensor.vp_condenser_bt12',
 'sensor.vp_power_internal_add_heat', 'sensor.vp_int_elec_add_heat',
 'sensor.vp_hot_water_top_bt7', 'sensor.vp_hot_water_charging_bt6',
 'sensor.vp_reference_air_speed_sensor', 'select.vp_set_max_electrical_add', 'select.vp_op_mode')


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def fresh(state, now):
    if not state or state.state in ('unknown', 'unavailable') or state.attributes.get('restored'):
        return False
    reported = getattr(state, 'last_reported', None)
    return reported is not None and -5 <= now - reported.timestamp() <= 1800


def offset_levels(control):
    """Return the native actuator grid, bounded even for invalid metadata."""
    lower, upper = (number(control.attributes.get(k)) for k in ('min', 'max'))
    step = number(control.attributes.get('step', 1.))
    if lower is None or upper is None or step is None or step <= 0 or lower > upper:
        return []
    count = math.floor((upper - lower) / step + 1e-8) + 1
    return [round(lower + i * step, 10) for i in range(count)] if count <= 2048 else []


def primary_target_settling(states, now, changed):
    """Require a stable target report after a recent primary offset change."""
    primary = states.get(C1)
    if reported_change := getattr(primary, 'last_changed', None):
        changed = max(changed, reported_change.timestamp())
    if not 0 <= now - changed < COMMIT_SECONDS:
        return False
    target = states.get(REQUIRED)
    if not fresh(target, now):
        return True
    target_changed = getattr(target, 'last_changed', None)
    since = max(changed, target_changed.timestamp()) if target_changed else changed
    return target.last_reported.timestamp() - since < 120.


def capacity_balance(states, now, room_min, room_max, response, compressor_heat_kw):
    """Find a C1 target for a cold secondary room with a fully loaded compressor."""
    if not response or (number(response.get('windows')) or 0) < 6:
        return None
    if not fresh(states.get(PRIORITY), now) or states[PRIORITY].state != 'Heating':
        return None
    for entity in ('sensor.vp_status', 'sensor.vp_status_compressor'):
        status = states.get(entity)
        if fresh(status, now) and any(word in status.state.lower() for word in ('defrost', 'avfrost')):
            return None
    entities = (ROOM1, ROOM2, C1, SUPPLY, REQUIRED, C2_SUPPLY, C2_REQUIRED,
                'sensor.vp_degree_minutes_2', 'sensor.vp_current_compressor_frequency',
                'sensor.vp_max_compressor_frequency', 'sensor.vp_power_internal_add_heat')
    values = [number(states[e].state) if fresh(states.get(e), now) else None for e in entities]
    if None in values:
        return None
    room1, room2, offset, supply, target, secondary_supply, secondary_target, dm, hz, max_hz, inline = values
    if not (5 <= room2 < room_min and room_min + .25 <= room1 <= room_max and room1 - room2 >= .3):
        return None
    if not (20 <= max_hz <= 150 and .9 * max_hz <= hz <= 150 and -3000 <= dm <= -300 and 0 <= inline <= .05):
        return None
    if not (15 <= supply <= 60 and 5 <= secondary_supply <= 60 and 5 <= secondary_target <= 80):
        return None
    if abs(secondary_supply - supply) > 2 or secondary_target - secondary_supply < 1:
        return None
    gain = number(response.get('offset_gain'))
    coefficients = response.get('theta')
    if gain is None or not 0 < gain <= 10 or not isinstance(coefficients, (list, tuple)) or len(coefficients) != 4:
        return None
    theta = [number(x) for x in coefficients]
    capacity = number(compressor_heat_kw)
    if None in theta or capacity is None or capacity <= 0:
        return None
    if not (0 <= theta[0] <= 2 and 0 <= theta[1] <= 2 and 0 <= theta[2] < 1 and -2 <= theta[3] <= 2):
        return None
    # Preserve output up to the currently reported maximum on the same
    # nominal heat basis as the native model. The shunt heat split is unknown.
    needed = sustaining_supply_target(max(supply, secondary_supply), dm, capacity, theta)
    if needed is None or not 15 <= target <= 60:
        return None
    level = next((v for v in offset_levels(states[C1]) if needed <= target + gain * (v - offset)), None)
    if level is None:
        return None
    return {'offset': level, 'target_c': target + gain * (level - offset)}


def live_capacity_floor(states, now, current, response, compressor_heat_kw, compressor_only):
    """Translate sustained heating demand using the current primary curve."""
    entities = (C1, SUPPLY, REQUIRED, 'sensor.vp_degree_minutes_2')
    if not all(fresh(states.get(e), now) for e in entities):
        return None
    reported = [states[e].last_reported.timestamp() for e in entities]
    if now - min(reported) > 300 or max(reported) - min(reported) > 120:
        return None
    for entity in ('sensor.vp_status', 'sensor.vp_status_compressor'):
        status = states.get(entity)
        if fresh(status, now) and any(word in status.state.lower() for word in ('defrost', 'avfrost')):
            return None
    supply, target, dm = (number(states[e].state) for e in entities[1:])
    if None in (supply, target, dm) or not (5 <= supply <= 90 and 5 <= target <= 80 and -3000 <= dm <= 1000):
        return None
    gain = number(response.get('offset_gain')) or 2.5
    levels = offset_levels(states[C1])
    if not levels or not 0 < gain <= 10:
        return None
    if compressor_only:
        needed = compressor_only_supply_target(supply, dm)
    else:
        needed = sustaining_supply_target(supply, dm, compressor_heat_kw, response.get('theta', (.35, .25, .75, 0.)))
        if needed is None:
            needed = supply + 3.
    return next((v for v in levels if target + gain * (v - current) >= needed), levels[-1])


def thermostat_offset(current, cold_room, target):
    """Choose the primary offset from room temperature alone."""
    error = target - cold_room
    if error > .3:
        return max(0., current) + min(4., max(1., round(3 * error)))
    if error < -.3:
        return current - 1
    return current


def room_setpoints(options):
    """Resolve the preferred temperatures, inheriting C1 for older entries."""
    primary = number(options.get('room_target_c'))
    secondary = number(options.get('room2_target_c'))
    primary = primary if primary is not None and 5 <= primary <= 35 else 20.
    secondary = secondary if secondary is not None and 5 <= secondary <= 35 else primary
    return primary, secondary


def demand_temperature(primary, secondary, difference, minimum):
    """Translate a relative preference without hiding a measured room deficit."""
    if minimum is not None and difference < 0:
        # Fade out the allowance for a cooler C2 within the thermostat
        # deadband. Crossing the floor must not create a set-point-sized jump.
        difference *= min(1., max(0., (secondary - minimum) / .3))
    return min(primary, secondary - difference)


def calculate(states, now, hour, persistent_shortfall=False, control=None, options=None,
              response=None, compressor_heat_kw=4.2, recovery_offset=None, temporary_heat=NO_HEAT,
              target_settling=False, compressor_only=False, resuming=()):
    """Return bounded setting requests; release negative coasting if inputs fail."""
    if resuming is True:
        resuming = (C1, C2)
    if not all(fresh(states.get(e), now) and number(states[e].state) is not None for e in REQUIRED_READINGS):
        return release_coast(states, now, resuming)
    r1, r2, current1, current2 = (number(states[e].state) for e in REQUIRED_READINGS)
    if not 5 <= r1 <= 35 or not 5 <= r2 <= 35:
        return release_coast(states, now, resuming)
    if resuming:
        # Restart the thermostat and shunt from the native curve after an
        # intentional shutdown. Keep the actual readings for write comparison.
        current1, current2 = (
            min(offset_levels(states[entity]) or [current], key=abs)
            if entity in resuming and current == HEATING_OFF_OFFSET else current
            for entity, current in ((C1, current1), (C2, current2))
        )
    def value(entity):
        state = states.get(entity)
        return number(state.state) if state else None
    # Fallback is an ordinary stable thermostat, using the configured preference.
    # A lower comfort minimum is a planning constraint, not a price switch.
    target1, preferred2 = room_setpoints(options or {})
    setpoint_difference = preferred2 - target1
    minimum = number((control or {}).get('room_min_c', (options or {}).get('room_min_c', 19.)))
    if control is not None:
        target1 = float(control['target_c'])
    if control is not None and 'offset_c1' in control:
        next1=control['offset_c1']
        transition=control.get('c1_transition',{})
        next1=committed_offset(next1,current1,transition.get('direction',0),transition.get('time',0),now,
            control.get('protect_heating_capacity') or min(r1,r2)<control.get('room_min_c',19.)
            or max(r1,r2)>control.get('room_max_c',20.5))
    else:
        next1 = thermostat_offset(current1, demand_temperature(r1, r2, setpoint_difference, minimum), target1)
    maximum=number((options or {}).get('room_max_c',max(20.5,target1)))
    if control is None and maximum is not None and max(r1,r2)>maximum:
        next1=min(next1,current1-1)
    maximum = number((control or {}).get('room_max_c', maximum))
    balance = None
    if recovery_offset is None and minimum is not None and maximum is not None:
        balance = capacity_balance(states, now, minimum, maximum, response, compressor_heat_kw)
    if recovery_offset is not None:
        next1 = recovery_offset
    elif balance:
        next1 = balance['offset']
    elif (control or {}).get('confirm_capacity_balance'):
        # The planned trim was based on observed saturation. If that evidence
        # disappears, hold the offset unless a measured room limit is breached.
        next1 = current1
        if maximum is not None and max(r1, r2) > maximum:
            next1 -= 1
        elif minimum is not None and min(r1, r2) < minimum:
            next1 += 1
    primary=states[C1]
    lower=number(primary.attributes.get('min'));upper=number(primary.attributes.get('max'))
    if lower is not None and upper is not None:next1=max(lower,min(upper,next1))
    heating = states.get(PRIORITY) and states[PRIORITY].state == 'Heating'
    water_valid = all(fresh(states.get(e), now) for e in (SUPPLY, REQUIRED, PRIORITY))
    water_valid = water_valid and value(SUPPLY) is not None and value(REQUIRED) is not None
    planned_offset = next1
    if (recovery_offset is None and next1 < current1 and heating and water_valid
            and (value('sensor.vp_current_compressor_frequency') or 0) > 0
            and fresh(states.get('sensor.vp_current_compressor_frequency'), now)
            and minimum is not None and cooler_room_needs_heat((r1, r2), temporary_heat, minimum)):
        gain = number((response or {}).get('offset_gain')) or 2.5
        max_diff = number((options or {}).get('compressor_max_supply_diff_c')) or 10.
        next1 = limit_offset_drop(next1, current1, value(SUPPLY), value(REQUIRED), gain, max_diff,
                              offset_levels(primary))
    temporary_heat_trim = next1 != planned_offset
    before_protection = next1
    if (control and not control.get('locked') and recovery_offset is None
            and maximum is not None and max(r1, r2) <= maximum):
        if target_settling:
            next1 = max(next1, current1)
        elif control.get('protect_heating_capacity') and fresh(states.get(PRIORITY), now):
            if states[PRIORITY].state in ('Heating', 'Off'):
                floor = live_capacity_floor(states, now, current1, response or {}, compressor_heat_kw, compressor_only)
                next1 = max(next1, current1 if floor is None else floor)
    shortfall = bool(heating and water_valid and value(SUPPLY) < value(REQUIRED)-2)
    # C2 follows the measured primary room at the configured temperature
    # difference. Suspend a positive C2 preference when primary heat is scarce.
    upstairs_cold = minimum is not None and r1 < minimum
    downstairs_cold = minimum is not None and r2 < minimum
    scarce = upstairs_cold or balance is not None or (persistent_shortfall and shortfall)
    target2 = r1 if scarce and setpoint_difference > 0. else r1 + setpoint_difference
    if minimum is not None:
        target2 = max(minimum, target2)
    if maximum is not None:
        target2 = min(maximum, target2)
    secondary_error = target2 - r2
    # Either the requested or the delivered C2 supply can show the shunt
    # has no headroom, including when one of the two reports is missing.
    saturated = balance is not None or (water_valid and any(
        fresh(states.get(entity), now) and (temperature := value(entity)) is not None
        and temperature >= value(SUPPLY) - 1. for entity in (C2_REQUIRED, C2_SUPPLY)))
    # Permit recovery inside the normal deadband, but never integrate past
    # the shunt limit. Only trim for primary priority above the shared floor.
    levels = offset_levels(states[C2])
    next2 = current2
    if secondary_error < -.3 or (scarce and secondary_error < 0.):
        next2 = next((v for v in reversed(levels) if v < current2), current2)
    elif ((downstairs_cold or secondary_error > .3) and (not upstairs_cold or r2 < r1)
          and heating and water_valid and not saturated):
        next2 = next((v for v in levels if v > current2), current2)
    # Economy is an intentional DHW deferral preset, not a lower reserve.
    # Only a valid forecast supervisor may defer; fallback restores Normal.
    comfort = control['dhw'] if control is not None else 'Normal'
    writes = setting_writes(states, [(C1, next1), (C2, next2), (DHW, comfort)])
    return {'targets': [target1, target2], 'writes': writes, 'shortfall': shortfall,
            'capacity_balance': balance, 'offset_c1': next1, 'offset_c2': next2, 'temporary_heat_trim': temporary_heat_trim,
            'primary_capacity_protected': next1 != before_protection}


def setting_writes(states, candidates, *, force_offsets=False):
    writes = []
    for entity, proposed in candidates:
        state = states.get(entity)
        if not state or state.state in ('unknown', 'unavailable'):
            continue
        if entity == DHW:
            if proposed in state.attributes.get('options', []) and state.state != proposed:
                writes.append((entity, proposed))
        else:
            lo, hi = (number(state.attributes.get(k)) for k in ('min', 'max'))
            current = number(state.state)
            if (lo is not None and hi is not None and current is not None and lo <= proposed <= hi
                    and (force_offsets or abs(current-proposed) > .01)):
                writes.append((entity, proposed))
    return writes


def heating_switch_writes(states, now, enabled, *, result=None, force=False):
    """Resolve both curve offsets against the live native actuator grids."""
    candidates = []
    for entity, key in ((C1, 'offset_c1'), (C2, 'offset_c2')):
        state = states.get(entity)
        if not fresh(state, now):
            continue
        levels = offset_levels(state)
        if not levels:
            continue
        if enabled:
            neutral = min(levels, key=abs)
            desired = (result or {}).get(key, neutral)
            candidates.append((entity, min(levels, key=lambda offset: abs(desired - offset))))
        elif HEATING_OFF_OFFSET in levels:
            candidates.append((entity, HEATING_OFF_OFFSET))
    return setting_writes(states, candidates, force_offsets=force)


def restore_dhw(states):
    """Release deliberate deferral; leave an explicit Lux selection alone."""
    state=states.get(DHW)
    if state and state.state=='Economy' and 'Normal' in state.attributes.get('options',[]):
        return [(DHW,'Normal')]
    return []


def release_coast(states, now, resuming=()):
    # Release deliberate negative offsets even when a room sensor is lost.
    # Use the configured native curve (offset zero), never a stale room value.
    primary=states.get(C1);writes=restore_dhw(states)
    if fresh(primary,now) and number(primary.state) is not None:
        lower=number(primary.attributes.get('min'));upper=number(primary.attributes.get('max'))
        if lower is not None and upper is not None and lower<=0<=upper and float(primary.state)<0:
            writes.insert(0,(C1,0.))
    # One circuit can return long before the other or the room sensors.
    # Only release the shutdown value on circuits still awaiting resume.
    if resuming:
        for entity, value in heating_switch_writes(states, now, True):
            if entity in resuming and number(states[entity].state) == HEATING_OFF_OFFSET:
                writes = [(e, v) for e, v in writes if e != entity]
                writes.append((entity, value))
    return {'targets':[], 'writes':writes,'shortfall':False,'fallback_release':True}
