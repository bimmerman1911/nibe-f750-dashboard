"""One airflow qualification policy for live learning and Recorder replay."""
from .engine import fresh, number

FAN_SPEED = 'sensor.vp_exhaust_air_fan_speed'
BS1 = 'sensor.vp_value_air_velocity_sensor_bs1'
FLOW = 'sensor.vp_reference_air_speed_sensor'


def airflow_curve(percent):
    delta = percent - 80
    return 177.3 + 2.768 * delta + .02612 * delta * delta


PRESETS = tuple((percent, round(airflow_curve(percent), 1)) for percent in (78, 68, 85, 92, 98))


def fan_power_kw(percent, maximum_w=140.):
    """Same fan curve for preset trials, the fixed curve and recorded speed."""
    if percent is None:
        percent = PRESETS[0][0]
    if percent == 0:
        return 0.
    return .025 + max(0., maximum_w / 1000. - .025) * (percent / 100.)**3


def fan_percent(states, now):
    fan = states.get(FAN_SPEED)
    speed = number(fan.state) if fresh(fan, now) else None
    return speed if speed is not None and 0 <= speed <= 100 else None


def observed_mode(states, now):
    actual = fan_percent(states, now)
    return next((idx for idx, (percent, _) in enumerate(PRESETS)
                 if actual is not None and abs(actual - percent) <= 1.), None)


def measurement(states, now):
    """Return a live volume reading with provenance. Never infer training data from a cache.

    An installation without fan telemetry can still use the unit-bearing reference.
    A present but unrecognised speed cannot be assigned to any preset.
    """
    mode = observed_mode(states, now)
    fan = states.get(FAN_SPEED)
    if fan is not None and mode is None:
        return None
    changed = getattr(fan, 'last_changed', None)
    for entity in ((BS1, FLOW) if mode is not None else (FLOW,)):
        state = states.get(entity)
        if not fresh(state, now):
            continue
        # Recorder reconstructs unchanged states on each pump heartbeat. A
        # carried-forward value predating a speed change is still the old flow.
        stamp = getattr(state, 'recorded_at', state.last_reported)
        if changed and stamp < changed:
            continue
        value = number(state.state)
        if value is None:
            return None
        unit = str(state.attributes.get('unit_of_measurement') or '').lower().replace(' ', '')
        if unit in ('l/s', 'lps'):
            value *= 3.6
        elif unit not in ('m³/h', 'm3/h') and not (entity == BS1 and not unit):
            return None
        # Zero/very low flow is evidence against using even the planning cache.
        if value >= 50 and mode is not None:
            nominal = PRESETS[mode][1]
            # During a change adjacent presets can overlap. Once the fan is
            # settled, allow ordinary BS1 variation as the evaporator ices.
            settling = not changed or (stamp - changed).total_seconds() < 180
            if abs(value - nominal) > nominal * .12 or ((settling or entity == FLOW) and any(
                    abs(value - other) < abs(value - nominal) for _, other in PRESETS)):
                return None
        if value > 500:
            return None
        return {'time': stamp.timestamp(), 'flow': value, 'mode': mode, 'entity': entity,
                'unit': unit or 'unitless', 'calibration': 'Empirical BS1 preset' if entity == BS1
                else 'Reported reference'}
    return None


def airflow(states, now):
    sample = measurement(states, now)
    return sample['flow'] if sample and sample['flow'] >= 50 else None


def snapshot_at(snapshot, reported):
    """Hold Recorder states between pump heartbeats, preserving fan/flow order."""
    from types import SimpleNamespace
    return {e: SimpleNamespace(state=s.state, attributes=s.attributes, last_reported=reported,
                               recorded_at=s.last_updated, last_changed=getattr(s, 'last_changed', s.last_updated))
            for e, s in snapshot.items()}
