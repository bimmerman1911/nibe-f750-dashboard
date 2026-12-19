"""Electricity estimates for one local calendar day."""
from datetime import datetime, timedelta, timezone
from math import isfinite
from operator import itemgetter
from types import SimpleNamespace

from .engine import C1, C2, C2_REQUIRED, C2_SUPPLY, DHW, ROOM1, ROOM2, fresh, number, offset_levels
from .offset import ACTUATOR_READINGS, inputs
from .native_curve import curve_reading
from .native_supply import SupplyHistory
from .temporary_heat import NO_HEAT

BT1 = 'sensor.vp_current_outd_temp_bt1'
THERMAL_READINGS = (ROOM1, ROOM2, 'sensor.vp_hot_water_top_bt7', 'sensor.vp_hot_water_charging_bt6')
REFERENCE_ENTITIES = (*ACTUATOR_READINGS, *THERMAL_READINGS, DHW, C2, C2_REQUIRED, C2_SUPPLY,
                      'sensor.vp_status', 'sensor.vp_status_compressor')


def day_bounds(now, zone):
    start = datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def usage(steps, start, end):
    """Integrate electricity and covered seconds within a time window."""
    cost = seconds = 0.
    cursor = start
    for step in steps:
        a, b = max(cursor, step['start']), min(end, step['end'])
        if b > a:
            rate = (step['compressor_kw'] + step['inline_kw']) * step['price']
            cost += rate * (b - a) / 3600.
            seconds += b - a
            cursor = b
        if cursor >= end:
            break
    return {'sek': cost if seconds else None, 'seconds': seconds}


def power_rows(steps):
    """Keep the chosen inline replay's electricity and midnight reserve."""
    return [{key: step[key] for key in ('start', 'end', 'price', 'compressor_kw', 'inline_kw')}
            | ({'reserve': step['reserve']} if 'reserve' in step else {})
            for step in steps if all(key in step for key in ('start', 'end', 'price', 'compressor_kw', 'inline_kw'))]


def reserve_at(steps, midnight):
    return next((step.get('reserve') for step in steps if step['end'] == midnight), None)


def reserve_adjustment(reference, smart):
    """Value the heat Default would need to finish with Smart's reserve."""
    original, rates = reference.get('reserve'), reference.get('recovery')
    if not (original and rates and smart):
        return None
    try:
        space = ((smart['building_c'] - original['building_c']) * rates['building_kwh_per_c']
                 + smart['in_transit_kwh'] - original['in_transit_kwh'])
        water = (smart['tank_c'] - original['tank_c']) * rates['tank_kwh_per_c']
        cost = rates['price'] * (space / rates['space_cop'] + water / rates['tank_cop'])
    except (KeyError, TypeError, ZeroDivisionError):
        return None
    return cost if isfinite(cost) else None


def merge_usage(live, recovered):
    """Fill holes with Recorder intervals while keeping direct observations."""
    merged = list(live)
    index = 0
    for start, end, kw, price in recovered:
        while index < len(live) and live[index][1] <= start:
            index += 1
        cursor = start
        for i in range(index, len(live)):
            a, b, _, _ = live[i]
            if a >= end:
                break
            if a > cursor:
                merged.append((cursor, a, kw, price))
            cursor = max(cursor, b)
            if cursor >= end:
                break
        if cursor < end:
            merged.append((cursor, end, kw, price))
    return sorted(merged, key=itemgetter(0))


def restore_readings(saved):
    return {entity: SimpleNamespace(state=row['state'], attributes=row['attributes'],
                                    last_reported=datetime.fromtimestamp(row['reported'], timezone.utc))
            for entity, row in saved.items()}


class DailyReference:
    """Keep the initial readings and observed weather for today's independent replay."""
    def __init__(self):
        self.day = None
        self.anchor = None
        self.outdoor = {}
        self.warmth = {}
        self.previous = None
        self.curve = {}
        self.curve_setting = None
        self.curve_stable_since = None
        self.supply = SupplyHistory()

    def dump(self):
        return {'day': self.day, 'anchor': self.anchor, 'outdoor': self.outdoor, 'curve': self.curve,
                'supply_windows': self.supply.windows, 'warmth': self.warmth}

    def restore(self, saved):
        if isinstance(saved, dict):
            self.day = saved.get('day')
            self.anchor = saved.get('anchor')
            self.warmth = dict(saved.get('warmth') or {})
            # JSON stores weather pairs as lists. Restore the live representation.
            self.outdoor = {key: tuple(point) for key, point in (saved.get('outdoor') or {}).items()}
            self.curve = {key: tuple(point) for key, point in (saved.get('curve') or {}).items()}
            self.supply.windows = {key: tuple(row) for key, row in (saved.get('supply_windows') or {}).items()}

    def merge(self, earlier):
        if self.day is not None:
            self.curve = {**{key: point for key, point in earlier.curve.items()
                             if point[0] >= self.day - 3 * 86400}, **self.curve}
            self.supply.windows = {**{key: row for key, row in earlier.supply.windows.items()
                                      if row[0] >= self.day - 3 * 86400}, **self.supply.windows}
        if earlier.day != self.day:
            return
        self.outdoor = {**earlier.outdoor, **self.outdoor}
        self.warmth = {**earlier.warmth, **self.warmth}
        if earlier.anchor and (not self.anchor or earlier.anchor['time'] < self.anchor['time']):
            self.anchor = earlier.anchor

    def observe(self, states, now, zone, *, stored_heat_kw=None, temporary_heat=NO_HEAT):
        start, end = day_bounds(now, zone)
        if self.day != start:
            self.day, self.anchor, self.outdoor = start, None, {}
            self.warmth = {}
            self.curve = {key: point for key, point in self.curve.items() if point[0] >= start - 3 * 86400}
            self.supply.windows = {key: row for key, row in self.supply.windows.items() if row[0] >= start - 3 * 86400}
            if self.previous and 0 <= start - self.previous['time'] <= 180 and 0 < now - start <= 180:
                before = restore_readings(self.previous['readings'])
                if all(fresh(s, start) for s in before.values()):
                    self.anchor = {**self.previous, 'time': start}
                    profile = self.anchor.get('temporary_heat', NO_HEAT)
                    if any(excess or rate for excess, rate in profile):
                        self.warmth[str(start)] = (start, profile)
        # Keep the first known time of a disturbance, then sample its evolution
        # every five minutes. A zero profile closes an event explicitly.
        last = next(reversed(self.warmth.values()), None)
        active = any(excess or rate for excess, rate in temporary_heat)
        was_active = last and any(excess or rate for excess, rate in last[1])
        if (active and (not was_active or now - last[0] >= 300)) or (was_active and not active):
            self.warmth[str(now)] = (now, temporary_heat)
        state = states.get(BT1)
        outside = number(state.state) if fresh(state, now) else None
        if outside is not None and -55 <= outside <= 50:
            self.outdoor[str(int(now // 900))] = (now, outside)
        self.supply.observe(states, now)
        curve = curve_reading(states, now)
        if curve:
            setting = (curve[2], curve[4])
            if setting != self.curve_setting:
                self.curve_setting, self.curve_stable_since = setting, now
            elif now - self.curve_stable_since >= 180:
                self.curve[str(int(now // 300))] = curve
        else:
            self.curve_setting = None
        # Save a fresh candidate at the end of the day to cover midnight even
        # if the minute timer runs a few seconds after the boundary.
        if self.anchor and now < end - 180:
            return
        sample = inputs(states, now, 1.)
        if sample is None or outside is None or not offset_levels(states[C1]):
            return
        if not fresh(states.get(DHW), now) or states[DHW].state not in ('Normal', 'Economy', 'Lux'):
            return
        if any(not fresh(states.get(e), now) or number(states[e].state) is None for e in THERMAL_READINGS):
            return
        saved = {entity: {'state': state.state, 'reported': state.last_reported.timestamp(),
                          'attributes': ({k: state.attributes[k] for k in ('min', 'max', 'step') if k in state.attributes}
                                         if entity == C1 else {})}
                 for entity in REFERENCE_ENTITIES if (state := states.get(entity)) and fresh(state, now)}
        self.previous = {'time': now, 'outside': outside, 'readings': saved,
                         'stored_heat_kw': stored_heat_kw, 'temporary_heat': temporary_heat}
        if self.anchor is None:
            self.anchor = self.previous

    def snapshot(self):
        if not self.anchor:
            return None
        return {**self.anchor, 'day': self.day, 'outdoor': tuple(sorted(self.outdoor.values(), key=itemgetter(0))),
                'warmth': tuple(sorted(self.warmth.values(), key=itemgetter(0))),
                'curve': tuple(self.curve.values()), 'supply_windows': tuple(self.supply.windows.values())}
