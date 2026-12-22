"""Electricity estimates for one local calendar day."""
from datetime import datetime, timedelta, timezone
from operator import itemgetter
from types import SimpleNamespace

from .engine import C1, C2, C2_REQUIRED, C2_SUPPLY, DHW, ROOM1, ROOM2, fresh, number, offset_levels
from .economics import interval_kwh
from .defrost import STATUS
from .offset import ACTUATOR_READINGS, inputs
from .native_curve import curve_reading
from .native_supply import SupplyHistory
from .temporary_heat import NO_HEAT

BT1 = 'sensor.vp_current_outd_temp_bt1'
THERMAL_READINGS = (ROOM1, ROOM2, 'sensor.vp_hot_water_top_bt7', 'sensor.vp_hot_water_charging_bt6')
REFERENCE_ENTITIES = (*ACTUATOR_READINGS, *THERMAL_READINGS, DHW, C2, C2_REQUIRED, C2_SUPPLY,
                      *STATUS)


def day_bounds(now, zone):
    start = datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def usage(steps, start, end):
    """Integrate electricity and covered seconds within a time window."""
    cost = seconds = energy = fan_kwh = fan_sek = 0.
    cursor = start
    for step in steps:
        a, b = max(cursor, step['start']), min(end, step['end'])
        if b > a:
            kwh = interval_kwh(step, (b - a) / 3600.)
            fan = step.get('ventilation_fan_kw', 0.) * (b - a) / 3600.
            fan_kwh += fan
            fan_sek += fan * step['price']
            energy += kwh
            cost += kwh * step['price']
            seconds += b - a
            cursor = b
        if cursor >= end:
            break
    return {'sek': cost if seconds else None, 'seconds': seconds, 'kwh': energy,
            'fan_kwh': fan_kwh, 'fan_sek': fan_sek}


def power_steps(forecast, inline_allowed):
    """Cost and graph the heater replay only when permitted."""
    inline = forecast.get('inline_plan') if inline_allowed else None
    return (inline or {}).get('power_steps') or forecast.get('steps', [])


def power_rows(steps):
    """Keep the chosen inline replay's electricity, heat evidence and reserve."""
    fields = ('start', 'end', 'price', 'compressor_kw', 'inline_kw', 'reserve', 'action', 'activity',
              'space_heat_kwh', 'space_electric_kwh', 'dhw_heat_kwh', 'ventilation_fan_kw',
              'dhw_inline_kwh', 'room', 'outdoor', 'ventilation_airflow_m3h', 'ventilation_inlet_offset')
    return [{key: step[key] for key in fields if key in step}
            for step in steps if all(key in step for key in ('start', 'end', 'price', 'compressor_kw', 'inline_kw'))]


def reserve_at(steps, midnight):
    return next((step.get('reserve') for step in steps if step['end'] == midnight), None)


def normalize_usage(rows, cutoff=None):
    """Repair overlaps saved when Recorder ran past the first live sample.

    Rows were saved in append order. The first live tick can overlap several
    Recorder fragments split at minute and tariff boundaries. Give the newer
    run priority over them all, keeping earlier data wherever it fills a gap.
    """
    earlier = []
    current = []
    for row in rows:
        a, b = row[:2]
        if cutoff is not None:
            b = min(b, cutoff)
        if b <= a:
            continue
        if current and a < current[-1][1]:
            earlier = merge_usage(current, earlier) if earlier else current
            current = []
        current.append((a, b, *row[2:]))
    return merge_usage(current, earlier) if earlier else current


def merge_usage(live, recovered):
    """Fill holes with Recorder intervals while keeping direct observations."""
    # Pre-upgrade electricity rows have no load split. Attach Recorder's
    # classification without overwriting even a second of the original bill.
    merged = []
    j = 0
    for row in live:
        if len(row) < 9:
            middle = (row[0] + row[1]) / 2.
            while j < len(recovered) and recovered[j][1] <= middle:
                j += 1
            if j < len(recovered) and recovered[j][0] <= middle:
                row = (*row, *recovered[j][len(row):])
        merged.append(row)
    index = 0
    for start, end, *values in recovered:
        while index < len(live) and live[index][1] <= start:
            index += 1
        cursor = start
        for i in range(index, len(live)):
            a, b = live[i][:2]
            if a >= end:
                break
            if a > cursor:
                merged.append((cursor, a, *values))
            cursor = max(cursor, b)
            if cursor >= end:
                break
        if cursor < end:
            merged.append((cursor, end, *values))
    return sorted(merged, key=itemgetter(0))


def restore_readings(saved):
    return {entity: SimpleNamespace(state=row['state'], attributes=row['attributes'],
                                    last_changed=datetime.fromtimestamp(row['changed'], timezone.utc)
                                    if 'changed' in row else None,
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
        sample = inputs(states, now, 1., planning=True)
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
        for entity in STATUS:
            if entity in saved and (changed := getattr(states[entity], 'last_changed', None)):
                saved[entity]['changed'] = changed.timestamp()
        self.previous = {'time': now, 'outside': outside, 'readings': saved,
                         'stored_heat_kw': stored_heat_kw, 'temporary_heat': temporary_heat}
        if self.anchor is None:
            self.anchor = self.previous

    def snapshot(self, *, defrost_cycles=()):
        if not self.anchor:
            return None
        return {**self.anchor, 'day': self.day, 'defrost_cycles': tuple(defrost_cycles),
                'outdoor': tuple(sorted(self.outdoor.values(), key=itemgetter(0))),
                'warmth': tuple(sorted(self.warmth.values(), key=itemgetter(0))),
                'curve': tuple(self.curve.values()), 'supply_windows': tuple(self.supply.windows.values())}
