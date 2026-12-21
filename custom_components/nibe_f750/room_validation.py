"""Verify issued indoor forecasts against later, distinct room readings."""
from collections import defaultdict
from datetime import datetime
from math import ceil, isfinite

from .adaptive import filtered_heat
from .airflow import observed_mode
from .building import BT1
from .engine import C1, DHW, ROOM1, ROOM2, fresh, number
from .predictive import GAIN_BLOCK_HOURS

HORIZONS = (1, 4, 12)
ROOMS = (ROOM1, ROOM2)
PARAMETERS = ('heat_loss_kw_per_k', 'thermal_capacity_kwh_per_k', 'internal_gain_kw', 'heating_lag_hours')
TOLERANCE = 300
MAX_RECORDS = 192


def _forecast(plan):
    """Interpolate the final simulation, including its non-aligned command boundaries."""
    origin = plan['generated_at']
    targets = {}
    steps = []
    previous = None
    for row in plan['steps']:
        start, end = row['start'], row['end']
        if end <= start or abs(start - (steps[-1][0] if steps else origin)) > 1:
            break
        rooms = [row['room1'], row['room2']]
        for horizon in HORIZONS:
            at = origin + horizon * 3600
            if start < at <= end:
                if previous is None and at < end:
                    continue
                fraction = (at - start) / (end - start)
                expected = [a + fraction * (b - a) for a, b in zip(previous or rooms, rooms)]
                targets[str(horizon)] = {'predicted': expected, 'actual': [None, None]}
        previous = rooms
        steps.append([end, row['outdoor'], row['space_heat_kwh'] * 3600 / (end - start),
                      row.get('ventilation_mode'), row.get('inline_kw', 0.)])
        if end >= origin + 12 * 3600:
            break
    if not targets:
        return None
    finish = origin + max(map(int, targets)) * 3600
    commands = [[c['end'], c['offset'], c['dhw_mode']] for c in plan['commands'] if c['start'] < finish]
    warm = any(v[0] for v in plan.get('planning', {}).get('initial_state', {}).get('temporary_heat', ()))
    return {'at': origin, 'plan_id': plan['plan_id'], 'targets': targets,
            'parameters': {key: plan['model'][key] for key in PARAMETERS},
            'issued_gains': list(plan['model'].get('background_gain_kw', ())),
            'steps': steps, 'commands': commands, 'last': origin, 'warm': warm,
            'tracking': {'weather': 0., 'weather_seconds': 0., 'heat': 0., 'heat_seconds': 0.,
                         'stored_error': 0., 'delivered_error': 0., 'unexpected_heat': warm,
                         'mismatch': 0., 'longest_mismatch': 0., 'controls': 0., 'different': 0.}}


def _track(record, states, now, heat, warming, enabled):
    """Accumulate context while the original forecast is outstanding."""
    start = record['last']
    elapsed = now - start
    if elapsed <= 0:
        return
    record['last'] = now
    track = record['tracking']
    if elapsed > 180:
        track['mismatch'] = 0.
        return
    track['unexpected_heat'] |= warming and not record['warm']
    record['warm'] = warming
    if not enabled:
        track['paused'] = True
        track['different'] += elapsed
        return
    midpoint = (start + now) / 2
    slot = next((s for s in record['steps'] if s[0] > midpoint), None)
    command = next((c for c in record['commands'] if c[0] > midpoint), None)
    if not slot or not command:
        return
    _, outdoor, predicted_kw, fan, inline = slot
    if inline > .05 or (heat is not None and heat.inline > .05):
        track['inline'] = True
    outside = states.get(BT1)
    value = number(outside.state) if fresh(outside, now) else None
    if value is not None and -55 <= value <= 50:
        track['weather'] += elapsed * (outdoor - value)
        track['weather_seconds'] += elapsed
    mode = observed_mode(states, now) if fan is not None else None
    if not all(fresh(states.get(e), now) for e in (C1, DHW)) or (fan is not None and mode is None):
        track['mismatch'] = 0.
        return
    track['controls'] += elapsed
    if number(states[C1].state) != command[1] or states[DHW].state != command[2] or fan != mode:
        track['different'] += elapsed
        track['mismatch'] += elapsed
        track['longest_mismatch'] = max(track['mismatch'], track['longest_mismatch'])
        return
    track['mismatch'] = 0.
    if heat is not None and heat.heat is not None and heat.inline <= .05 and inline <= .05:
        # Compare average thermal output only while the requested settings
        # match. A single defrost or start is not a response failure.
        track['heat'] += elapsed * (predicted_kw - heat.heat)
        track['heat_seconds'] += elapsed
        if 'stored_error' in track:
            track['stored_error'], delivered = filtered_heat(
                track['stored_error'], predicted_kw - heat.heat, elapsed / 3600,
                record['parameters']['heating_lag_hours'])
            track['delivered_error'] += elapsed * delivered


def _context(track, duration):
    """Flags can coincide. They describe observed differences, not proof of cause."""
    weather = track['weather'] / track['weather_seconds'] if track['weather_seconds'] >= .7 * duration else None
    heat = track['heat'] / track['heat_seconds'] if track['heat_seconds'] >= .7 * duration else None
    tags = []
    if track['controls'] < .7 * duration or weather is None or heat is None:
        tags.append('incomplete_evidence')
    if track.get('paused') or track['longest_mismatch'] >= 300 or track['different'] >= .1 * duration:
        tags.append('changed_commands')
    if track['unexpected_heat']:
        tags.append('unexpected_heat')
    if weather is not None and abs(weather) >= 1.5:
        tags.append('weather')
    if heat is not None and abs(heat) >= .35:
        tags.append('pump_response')
    usable = (not tags and not track.get('inline') and 'delivered_error' in track
              and min(track['weather_seconds'], track['heat_seconds']) >= .9 * duration)
    return {'flags': tags, 'outdoor_bias_c': weather, 'output_bias_kw': heat,
            'delivered_bias_kw': track['delivered_error'] / track['heat_seconds'] if usable else None,
            'different_command_minutes': round(track['different'] / 60., 1)}


def _metrics(values):
    return {'reports': len(values),
            'bias_c': round(sum(values) / len(values), 4) if values else None,
            'mae_c': round(sum(map(abs, values)) / len(values), 4) if values else None}


def _valid(row):
    """Keep broken local validation data out of the control path."""
    if not isinstance(row, dict) or not isfinite(row['at']) or not row['targets']:
        return False
    if not all(isfinite(row['parameters'][k]) for k in PARAMETERS):
        return False
    gains = row.get('issued_gains')
    if gains and (len(gains) != 24 // GAIN_BLOCK_HOURS or not all(-3 <= g <= 4 for g in gains)):
        return False
    for h, p in row['targets'].items():
        if h not in ('1', '4', '12') or len(p['predicted']) != 2 or len(p['actual']) != 2:
            return False
        if not all(isfinite(v) for v in p['predicted']):
            return False
        for actual in p['actual']:
            if actual is not None:
                v, at = actual
                if not 5 <= v <= 35 or not abs(at - row['at'] - int(h)*3600) <= TOLERANCE:
                    return False
        if p.get('done') and not all(isinstance(flag, str) for flag in p['flags']):
            return False
        if p.get('delivered_bias_kw') is not None and not all(
                isfinite(p[k]) for k in ('delivered_bias_kw', 'outdoor_bias_c')):
            return False
    if 'tracking' in row:
        track = row['tracking']
        if 'stored_error' in track and not all(isfinite(track[k]) for k in ('stored_error', 'delivered_error')):
            return False
        if not (isfinite(row['last']) and isinstance(row['warm'], bool)
                and isinstance(track['unexpected_heat'], bool)
                and all(isfinite(track[k]) for k in ('controls', 'different', 'mismatch', 'longest_mismatch',
                                                     'weather', 'weather_seconds',
                                                     'heat', 'heat_seconds'))):
            return False
        if not all(isfinite(end) and isfinite(offset) for end, offset, _ in row['commands']):
            return False
        if not all(all(isfinite(v) for v in (end, outside, heat, inline))
                   for end, outside, heat, _, inline in row['steps']):
            return False
    return True


class RoomValidation:
    """Keep up to two days of quarter-hour forecasts independently of replans."""
    def __init__(self):
        self.records = []
        self.dirty = False
        self._summary = None

    def restore(self, rows):
        if not isinstance(rows, list):
            return
        self._summary = None
        for row in rows[-MAX_RECORDS:]:
            try:
                if not _valid(row):
                    continue
                if not self.records or row['at'] // 900 > self.records[-1]['at'] // 900:
                    self.records.append(row)
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                continue

    def capture(self, plan):
        origin = plan.get('generated_at')
        if (not plan.get('plan_id') or not plan.get('steps') or origin is None or
                (self.records and origin // 900 <= self.records[-1]['at'] // 900)):
            return
        row = _forecast(plan)
        if row:
            self.records.append(row)
            del self.records[:-MAX_RECORDS]
            self._summary = None
            self.dirty = True

    def observe(self, states, now, heat, warming, enabled):
        for record in self.records:
            if 'tracking' not in record or now <= record['last']:
                continue
            _track(record, states, now, heat, warming, enabled)
            for h, point in record['targets'].items():
                duration = int(h) * 3600
                deadline = record['at'] + duration
                if point.get('done') or now < deadline:
                    continue
                if 'flags' not in point:
                    point.update(_context(record['tracking'], duration))
                for i, entity in enumerate(ROOMS):
                    state = states.get(entity)
                    value = number(state.state) if fresh(state, now) else None
                    if value is None or not 5 <= value <= 35:
                        continue
                    stamp = state.last_reported.timestamp()
                    if not record['at'] < stamp <= now or abs(stamp - deadline) > TOLERANCE:
                        continue
                    prev = point['actual'][i]
                    if prev is None or abs(stamp - deadline) < abs(prev[1] - deadline):
                        point['actual'][i] = [value, stamp]
                if now >= deadline + TOLERANCE or all(a and a[1] >= deadline for a in point['actual']):
                    point['done'] = True
                    self._summary = None
                    self.dirty = True
            if all(p.get('done') for p in record['targets'].values()):
                for key in ('tracking', 'steps', 'commands', 'last'):
                    del record[key]

    def gain_feedback(self, now, parameters, zone):
        """Recover the implied gain from distinct, matched one-hour forecasts."""
        result = defaultdict(list)
        end = float('-inf')
        for r in self.records:
            origin = r['at']
            if (origin < end or not 3600 <= now - origin <= 48 * 3600
                    or r['parameters'] != parameters or not r.get('issued_gains')):
                continue
            point = r['targets'].get('1')
            if (not point or not point.get('done') or point['flags'] or not all(point['actual'])
                    or point.get('delivered_bias_kw') is None):
                continue
            block = datetime.fromtimestamp(origin, zone).hour // GAIN_BLOCK_HOURS
            if datetime.fromtimestamp(origin + 3599, zone).hour // GAIN_BLOCK_HOURS != block:
                continue
            errors = [actual - predicted for (actual, stamp), predicted in zip(point['actual'], point['predicted'])
                      if stamp <= now and abs(stamp - origin - 3600) <= 120]
            if len(errors) != 2 or errors[0] * errors[1] < 0:
                continue
            # Bias inputs are forecast minus actual. Remove their effect from
            # the room miss. A positive remainder means too little gain.
            residual = (sum(errors) / 2 * parameters['thermal_capacity_kwh_per_k']
                        + point['outdoor_bias_c'] * parameters['heat_loss_kw_per_k']
                        + point['delivered_bias_kw'])
            if abs(residual) <= 2.:
                result[block].append(r['issued_gains'][block] + residual)
                end = origin + 3600
        return result

    def summary(self, now, parameters=None):
        """One score per room report and horizon. Positive means too warm."""
        cache_key = (int(now // 60), tuple(parameters.items()) if parameters else None)
        if self._summary is not None and self._summary[0] == cache_key:
            return self._summary[1]
        records = [r for r in self.records if 0 <= now - r['at'] <= 7 * 86400
                   and (parameters is None or r['parameters'] == parameters)]
        out = {}
        margin = 0.
        for h in HORIZONS:
            rooms = out[f'{h}h'] = {}
            for i, key in enumerate(('c1', 'c2')):
                distinct = {}
                for r in records:
                    p = r['targets'].get(str(h))
                    if not p or not p.get('done') or not (actual := p['actual'][i]):
                        continue
                    value, stamp = actual
                    distance = abs(stamp - r['at'] - h * 3600)
                    if stamp <= now and (stamp not in distinct or distance < distinct[stamp][0]):
                        distinct[stamp] = (distance, p['predicted'][i] - value, p['flags'])
                groups = defaultdict(list)
                hourly = defaultdict(list)
                for stamp, (_, error, flags) in distinct.items():
                    for flag in flags or ['matched']:
                        groups[flag].append(error)
                    if not {'changed_commands', 'unexpected_heat', 'incomplete_evidence'}.intersection(flags):
                        hourly[int(stamp // 3600)].append(error)
                # Limit correlated replans to one contribution per observed
                # hour. Allow for the optimistic tail, never lower the floor.
                values = sorted(sum(errors)/len(errors) for errors in hourly.values())
                allowance = max(0., values[ceil(.75 * len(values)) - 1]) if len(values) >= 4 else 0.
                margin = max(margin, allowance)
                rooms[key] = {**_metrics([entry[1] for entry in distinct.values()]),
                              'by_condition': {name: _metrics(errors) for name, errors in groups.items()},
                              'eligible_hours': len(values), 'optimistic_error_c': round(allowance, 3)}
        result = {'horizons': out, 'recovery_margin_c': round(min(.25, margin), 3)}
        self._summary = (cache_key, result)
        return result
