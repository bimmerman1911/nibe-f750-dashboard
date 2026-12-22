"""Learn the next F750 defrost from operating intervals and observed status edges.

Use only the current run for event timing. Later cycles remain represented by
the existing sustained-capacity and COP estimates.
"""
from collections import deque
from math import isfinite
from statistics import median

from .airflow import BS1, FAN_SPEED, FLOW, airflow_curve
from .engine import PRIORITY, fresh, number

DROP = 'sensor.vp_decrease_from_reference_value'
BT21 = 'sensor.vp_extract_air_bt21'
BT16 = 'sensor.vp_evaporator_bt16'
FREQUENCY = 'sensor.vp_current_compressor_frequency'
STATUS = ('sensor.vp_status', 'sensor.vp_status_compressor')
WINDOW = 900
MAX_GAP = 180
MIN_RISK = .60
THERMAL_ONLY_RISK = .70
HISTORY = 28 * 86400
FEATURES = {'drop_pct': (-10., 35., 2.), 'bt21_c': (-35., 45., 2.),
            'bt16_c': (-40., 40., 3.), 'fan_pct': (1., 100., 10.),
            'hz': (20., 150., 16.), 'run_minutes': (0., 360., 20.)}


def overlap(event, start, end):
    """Fractions of a simulation step in defrost and the following clear period.

    The outcome is a blend of an explicitly timed cycle and the usual
    sustained estimate. Keep the forecast local to the current frost build-up.
    """
    if end <= start or not event or not event['weight']:
        return 0., 0.
    a, b = event['start'], event['end']
    if end <= a or start >= b+1800:
        return 0., 0.
    scale = event['weight'] / (end-start)
    blocked = max(0., min(end, b) - max(start, a)) * scale
    clear = max(0., min(end, b+min(1800., 3*(b-a))) - max(start, b)) * scale
    return min(1., blocked), min(1., clear)


def _recent(state, now):
    return fresh(state, now) and now - state.last_reported.timestamp() <= 300


def active(states, now):
    return any(_recent(states.get(e), now) and any(word in states[e].state.lower()
               for word in ('defrost', 'avfrost')) for e in STATUS)


def initial_defrost(states, start, cycles):
    """Reconstruct only the defrost in progress at the fixed-curve start."""
    for row in reversed(cycles):
        begin = row['at']
        end = begin + row['seconds']
        if begin <= start < end:
            return {'at': start, 'active': True, 'start': begin, 'end': end,
                    'weight': 1., 'source': 'Recorded cycle'}
    if not active(states, start):
        return None
    # A restart or missing pre-defrost telemetry can prevent recording the
    # completed cycle. Use the same remaining-duration estimate as live control.
    history = DefrostHistory()
    history.cycles.extend(cycles)
    history.observe(states, start)
    return {**history.outlook, 'source': 'Estimated duration'}


def _value(states, key, now, low, high, units=None, since=None):
    state = states.get(key)
    if not _recent(state, now):
        return None
    if since and getattr(state, 'recorded_at', state.last_reported) < since:
        return None
    unit = str(state.attributes.get('unit_of_measurement') or '').lower().replace(' ', '')
    if units is not None and unit not in units:
        return None
    value = number(state.state)
    if value is not None and low <= value <= high:
        return value
    return None


def airflow_drop(states, now, fan, changed):
    """Reject fan transients and stale reference values. Never synthesize a zero."""
    if (FAN_SPEED in states and fan is None) or (changed and now - changed.timestamp() < 600):
        return None, None
    drop = _value(states, DROP, now, -10., 35., ('%', ''), changed)
    if drop is not None:
        return drop, 'sensor'
    # Only use a real pair, never a cached or preset airflow as the reference.
    if fan is None or fan < 40:
        return None, None
    ref = _value(states, FLOW, now, 50., 500., ('m³/h', 'm3/h'), changed)
    flow = _value(states, BS1, now, 50., 500., ('m³/h', 'm3/h', ''), changed)
    if ref and flow and abs(ref / airflow_curve(fan) - 1.) <= .15:
        inferred = 100. * (1. - flow / ref)
        if -10 <= inferred <= 35:
            return inferred, 'BS1/reference'
    return None, None


def _prior(x):
    """Smoothed starting estimates from the November/December heating checks."""
    drop, outlet, evap = x['drop_pct'], x['bt21_c'], x['bt16_c']
    run = x['run_minutes']
    if outlet is None and drop is None and evap is None:
        return None
    if outlet is None:
        thermal = .35 if evap is not None and evap <= -15 else .12
    elif outlet <= -13:
        thermal = .81 if run >= 45 else .65 if run >= 30 else .42
    elif outlet <= -10:
        thermal = .52 if run >= 45 else .40 if run >= 30 else .13
    else:
        thermal = .04
    if drop is None:
        risk = thermal
    else:
        air = .84 if drop >= 8 else .56 if drop >= 6 else .21 if drop >= 4 else .08
        risk = .72 * air + .28 * thermal
    if (outlet is not None and outlet >= 0) or (evap is not None and evap >= 0):
        risk = min(.06, risk)
    if x['dhw']:
        # The heating thresholds had very little direct DHW support.
        risk = .5 * risk + .08
    return risk


def _distance(x, row):
    distance = 0.
    for key, (_, _, scale) in FEATURES.items():
        a, b = x[key], row[key]
        if a is not None:
            if b is None:
                distance += 3. if key == 'drop_pct' else 1.
            else:
                if key == 'run_minutes':
                    a, b = min(a, 75.), min(b, 75.)
                distance += ((a-b)/scale)**2
    return distance


def _threshold(x):
    return MIN_RISK if x['drop_pct'] is not None else THERMAL_ONLY_RISK


def _valid(row):
    if not isinstance(row, dict) or type(row.get('dhw')) is not bool:
        return False
    if any(key not in row or row[key] is not None and
           (type(row[key]) not in (int, float) or not lo <= row[key] <= hi)
           for key, (lo, hi, _) in FEATURES.items()):
        return False
    return (row['run_minutes'] is not None and row['hz'] is not None and
            type(row.get('at')) in (int, float) and isfinite(row['at']) and row['at'] > 0)


class DefrostHistory:
    """One labelled first observation per quarter and one duration per complete event."""
    def __init__(self):
        self.windows = deque(maxlen=960)
        self.cycles = deque(maxlen=192)
        self.last = self.current = self.pending = self.started = self.before = None
        self.last_window = None
        self.running_since = self.fan_changed = None
        self.fan = None
        self.observed = False
        self.dirty = False
        self.outlook = None

    def dump(self):
        return {'windows': list(self.windows), 'cycles': list(self.cycles)}

    def restore(self, data):
        if not isinstance(data, dict):
            return
        for key in ('windows', 'cycles'):
            rows = data.get(key)
            target = getattr(self, key)
            if not isinstance(rows, list):
                continue
            for row in rows[-target.maxlen:]:
                if not _valid(row) or target and row['at'] <= target[-1]['at']:
                    continue
                if key == 'windows':
                    lead = row.get('lead')
                    if 'lead' not in row or lead is not None and not (type(lead) in (float, int) and 0 < lead <= WINDOW):
                        continue
                    if target and target[-1]['at']//WINDOW == row['at']//WINDOW:
                        continue
                    p = row.get('prediction')
                    if p is not None and not (type(p) in (float, int) and 0 <= p <= 1):
                        continue
                    self.last_window = row['at']//WINDOW
                elif not (type(row.get('seconds')) in (float, int) and 120 <= row['seconds'] <= 3600):
                    continue
                target.append(row)

    def merge(self, history):
        for key in ('windows', 'cycles'):
            target = getattr(self, key)
            # Backfill ends where live observation starts. Prefer any live overlap.
            cutoff = target[0]['at'] if target else float('inf')
            if key == 'windows' and self.pending:
                cutoff = min(cutoff, self.pending['at'])
            for row in reversed(getattr(history, key)):
                if len(target) >= target.maxlen:
                    break
                if row['at'] + (WINDOW if key == 'windows' else row['seconds']) <= cutoff:
                    target.appendleft(row)
        if self.windows and self.pending is None:
            self.last_window = self.windows[-1]['at']//WINDOW

    def _duration(self, now, x, elapsed=0.):
        # A long defrost already underway belongs to the surviving tail.
        durations = [row for row in self.cycles if row['seconds'] <= now-row['at'] <= HISTORY
                     and row['seconds'] > elapsed]
        if x:
            similar = [r for r in durations if r['dhw'] == x['dhw']]
            if len(similar) >= 3:
                durations = sorted(similar, key=lambda r: _distance(x, r))[:15]
        estimate = median([r['seconds'] for r in durations] + [630., 630.]) if elapsed < 630 else (
            median([r['seconds'] for r in durations]) if len(durations) >= 3 else elapsed+180.)
        return round(min(3600., max(elapsed+60., estimate)))

    def forecast(self, now):
        if self.last is None or not 0 <= now-self.last <= MAX_GAP:
            return None
        if self.observed:
            elapsed = max(0., now-self.started)
            seconds = self._duration(now, self.before, elapsed)
            return {'at': now, 'active': True, 'start': self.started, 'end': now+max(60., seconds-elapsed),
                    'duration_minutes': round(seconds/60., 2), 'probability_15m': None,
                    'weight': 1., 'features': self.before}
        x = self.current
        if not x or (base := _prior(x)) is None:
            return None
        neighbors = []
        for row in reversed(self.windows):
            if row['at']+WINDOW > now or now-row['at'] > HISTORY or row['dhw'] != x['dhw']:
                continue
            # A large archive with no airflow readings should not drown
            # out the much more specific signal once it becomes available.
            if x['drop_pct'] is not None and row['drop_pct'] is None:
                continue
            distance = _distance(x, row)
            if distance < 9:
                neighbors.append((distance, row))
        neighbors.sort(key=lambda pair: pair[0])
        matches = [(1./(1.+d), r['lead']) for d,r in neighbors[:48]]
        support = sum(w for w,_ in matches)
        positives = sum(w for w,t in matches if t is not None)
        risk = (base*6 + positives)/(6+support)
        lead = 360 if (x['drop_pct'] or 0.) >= 8 else 480
        lead = (lead*3 + sum(w*t for w,t in matches if t is not None))/(3+positives)
        seconds = self._duration(now, x)
        # A recently warmed coil and a just-started compressor can look
        # like an older run in sparse neighbourhoods. Require corroboration.
        if any(x[key] is not None and x[key] >= 0. for key in ('bt21_c','bt16_c')):
            risk = min(.10, risk)
        if x['drop_pct'] is None and x['run_minutes'] < 15:
            risk = min(.35, risk)
        risk = round(risk, 4)
        likely = risk >= _threshold(x)
        start = now+round(lead) if likely else None
        return {'at': now, 'active': False, 'probability_15m': round(risk, 4),
                'start': start, 'end': start+seconds if likely else None,
                'duration_minutes': round(seconds/60., 2), 'weight': risk if likely else 0.,
                'threshold': _threshold(x),
                'similar_windows': len(matches), 'features': x}

    def _break_run(self):
        self.running_since = self.started = self.current = self.pending = self.before = None
        self.observed = False
        self.outlook = None

    def observe(self, states, now, *, historical=False):
        """Learn from fresh status transitions, including intervals without a start."""
        if self.last is not None and now <= self.last:
            return False
        before = self.observed
        if self.last is None or now-self.last > MAX_GAP:
            self._break_run()
        self.last = now
        blowing = states.get(FAN_SPEED)
        fan = _value(states, FAN_SPEED, now, 1., 100.)
        if fan != self.fan:
            self.pending = None
            self.fan_changed = (now if self.fan is not None else None)
            self.fan = fan
        frost = active(states, now)
        status = states.get(STATUS[0])
        if not frost and not _recent(status, now):
            self._break_run()
            return before
        # Treat the status timestamp as the edge, allowing for polling jitter.
        edge = next((states[e] for e in STATUS if _recent(states.get(e), now)
                     and any(w in states[e].state.lower() for w in ('defrost','avfrost'))), status)
        change = getattr(edge, 'last_changed', None)
        at = change.timestamp() if change and 0 <= now-change.timestamp() <= 3600 else now
        if frost and not self.observed:
            self.started = at
            self.before = self.current
        elif self.observed and not frost:
            elapsed = at-self.started
            if self.before and 120 <= elapsed <= 3600:
                self.cycles.append({**self.before, 'at': self.started, 'seconds': round(elapsed, 2)})
                self.dirty = True
            self.before = self.started = None
        self.observed = frost
        if self.pending and (frost or status.last_reported.timestamp()-self.pending['at'] >= WINDOW):
            lead = at-self.pending['at'] if frost else None
            if lead is None or lead > 0:
                self.windows.append({**self.pending, 'lead': lead if lead and lead <= WINDOW else None})
                self.dirty = True
            self.pending = None
        hz = _value(states, FREQUENCY, now, 0., 150.)
        mode = status.state if status else None
        if mode not in ('Heating', 'Hot water', 'Off', 'Starting') and _recent(states.get(PRIORITY), now):
            mode = states[PRIORITY].state
        if frost or hz is None or hz < 20 or mode not in ('Heating', 'Hot water'):
            self.current = self.pending = self.running_since = None
        else:
            if self.running_since is None:
                self.running_since = now
            changed = getattr(blowing, 'last_changed', None)
            drop, src = airflow_drop(states, now, fan, changed)
            if self.fan_changed and now-self.fan_changed < 600:
                drop = src = None
            self.current = {'at': now, 'drop_pct': drop, 'source': src, 'fan_pct': fan,
                            'bt21_c': _value(states, BT21, now, -35., 45., ('°c', 'c')),
                            'bt16_c': _value(states, BT16, now, -40., 40., ('°c', 'c')),
                            'hz': hz, 'dhw': mode == 'Hot water',
                            'run_minutes': min(360., (now-self.running_since)/60.)}
        if not historical:
            self.outlook = self.forecast(now)
        if (self.current and _prior(self.current) is not None and not self.pending
                and self.last_window != now//WINDOW):
            self.last_window = now//WINDOW
            self.pending = {**self.current, 'prediction': self.outlook['probability_15m'] if self.outlook else None}
        return before != frost

    def diagnostics(self):
        scored = [w for w in self.windows if w.get('prediction') is not None]
        alerts = [w for w in scored if w['prediction'] >= _threshold(w)]
        return {'current': self.outlook, 'completed_windows': len(self.windows),
                'durations': len(self.cycles), 'live_checks': len(scored),
                'observed_starts': sum(w['lead'] is not None for w in scored),
                'warnings': len(alerts), 'correct_warnings': sum(w['lead'] is not None for w in alerts),
                'brier_score': (round(sum((w['prediction']-int(w['lead'] is not None))**2
                                          for w in scored)/len(scored), 4) if scored else None)}
