"""Four-hour F750 preset decisions and observed sensible heat recovery."""
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from math import isfinite
from statistics import mean, median
from types import SimpleNamespace

from .air_limit import FLOW, INLET, airflow
from .building import BT1, CONDENSER, FREQUENCY, HEARTBEAT, OUTLET, STATUS
from .economics import Recovery, plan_limits, selection_key
from .engine import PRIORITY, SUPPLY, fresh, number

FAN_SPEED = 'sensor.vp_exhaust_air_fan_speed'
BS1 = 'sensor.vp_value_air_velocity_sensor_bs1'
PERIOD = 4 * 3600
AIR_HEAT = .00034
MODE_DATAPOINT = 47260
HISTORY_ENTITIES = tuple(dict.fromkeys((FAN_SPEED, BS1, FLOW, BT1, INLET, OUTLET, CONDENSER, SUPPLY,
                                       FREQUENCY, PRIORITY, *STATUS, *HEARTBEAT)))


def airflow_curve(percent):
    delta = percent - 80
    return 177.3 + 2.768 * delta + .02612 * delta * delta


PRESETS = tuple((percent, round(airflow_curve(percent), 1)) for percent in (78, 68, 85, 92, 98))
NORMAL_FLOW = PRESETS[0][1]


def read_number(states, entity, now):
    state = states.get(entity)
    return number(state.state) if fresh(state, now) else None


def observed_mode(states, now):
    actual = read_number(states, FAN_SPEED, now)
    return next((idx for idx, (percent, _) in enumerate(PRESETS)
                 if actual is not None and abs(actual - percent) <= 1.), None)


def lease_end(lease, now):
    end = number(lease.get('until'))
    return end if end is not None and 0 < end <= now + PERIOD else 0.


def requested_mode(actual, now, lease, forecast, active):
    """Wait for native expiry before renewing a preset, including the same ID."""
    until = lease_end(lease, now)
    if actual is None or now < until:
        return None
    if actual != 0:
        # Allow a poll for the native return, then restore an owned preset
        # if the timer did not switch it back. Respect manual selections.
        return 0 if until and now >= until + 180 and actual == lease.get('mode') else None
    recommendation = forecast.get('ventilation', {})
    start = number(recommendation.get('start'))
    if (active and recommendation.get('mode') in range(1, 5) and start is not None
            and 0 <= now - start <= 180):
        return recommendation['mode']
    return None


@dataclass(frozen=True)
class Run:
    end: float
    mode: int
    outside: float
    supply: float
    inlet: float
    flow: float
    heat_per_hz: float
    dhw_per_hz: float
    defrost: float


class VentilationHistory:
    """Keep independent operating windows for each actual fan speed."""
    def __init__(self):
        self.runs = deque(maxlen=480)
        self.previous = None
        self.window = None
        self.history_checked = False
        self.revision = 0

    def dump(self):
        return {'history_checked': self.history_checked, 'runs': [asdict(row) for row in self.runs]}

    def restore(self, data):
        if not data:
            return
        for row in data.get('runs', [])[-480:]:
            try:
                run = Run(**row)
                if (all(isfinite(x) for x in asdict(run).values()) and run.mode in range(5)
                        and 50 <= run.flow <= 500 and 0 <= run.defrost <= 1
                        and 0 <= run.heat_per_hz <= .12 and 0 <= run.dhw_per_hz <= .12):
                    self.runs.append(run)
            except (TypeError, ValueError):
                continue
        self.history_checked = data.get('history_checked') is True

    def merge(self, history):
        rows = {(r.mode, int(r.end // 1800)): r for r in (*history.runs, *self.runs)}
        self.runs.clear()
        self.runs.extend(sorted(rows.values(), key=lambda row: row.end))
        self.history_checked = True
        self.revision += 1

    def observe(self, states, now, disturbed=False):
        mode = observed_mode(states, now)
        values = [read_number(states, e, now) for e in (BT1, SUPPLY, INLET, OUTLET, CONDENSER, FREQUENCY)]
        priority = states.get(PRIORITY)
        statuses = [states[e].state.casefold() for e in STATUS if fresh(states.get(e), now)]
        if (disturbed or mode is None or None in values or not fresh(priority, now) or not statuses
                or priority.state not in ('Heating', 'Hot water', 'Off')):
            self.previous = self.window = None
            return
        outside, supply, inlet, outlet, condenser, hz = values
        if not (-50 <= outside <= 45 and 5 <= supply <= 75 and 8 <= inlet <= 35
                and -35 <= outlet <= 40 and 0 <= hz <= 150 and 10 <= condenser <= 80):
            self.previous = self.window = None
            return
        # The supplied BS1 curve places the unitless reading on the airflow
        # scale for these presets. Use the reference if BS1 is unavailable.
        flow = read_number(states, BS1, now)
        if flow is None:
            flow = airflow(states, now)
        if flow is None or not 50 <= flow <= 500:
            self.previous = self.window = None
            return
        defrost = any('defrost' in s or 'avfrost' in s for s in statuses)
        recover = AIR_HEAT * flow * max(0., inlet - outlet) / hz if hz >= 20 and not defrost else 0.
        if not 0 <= recover <= .12:
            self.previous = self.window = None
            return
        current = (now, mode, outside, supply, inlet, flow, recover, priority.state, defrost)
        previous, self.previous = self.previous, current
        if previous is None or previous[1] != mode or not 30 <= now - previous[0] <= 180:
            self.window = None
            return
        elapsed = now - previous[0]
        if self.window is None:
            self.window = defaultdict(float)
        w = self.window
        _, _, outdoor, water, incoming, air, q_hz, operating, iced = previous
        w['duration'] += elapsed
        w['defrost'] += elapsed * iced
        if iced or (operating in ('Heating', 'Hot water') and q_hz):
            w['running'] += elapsed
        if q_hz and operating in ('Heating', 'Hot water'):
            active = 'dhw' if operating == 'Hot water' else 'heat'
            w[active] += elapsed
            w[active + '_q'] += elapsed * q_hz
            w['qualified'] += elapsed
            for key, value in (('outdoor', outdoor), ('water', water), ('incoming', incoming), ('flow', air)):
                w[key] += elapsed * value
        if w['duration'] >= 1800:
            self.window = None
            if w['qualified'] >= 600 and w['running']:
                weight = w['qualified']
                self.runs.append(Run(now, mode, w['outdoor']/weight, w['water']/weight, w['incoming']/weight,
                                     w['flow']/weight, w['heat_q']/w['heat'] if w['heat'] >= 600 else 0.,
                                     w['dhw_q']/w['dhw'] if w['dhw'] >= 600 else 0.,
                                     w['defrost']/w['running']))
                self.revision += 1


def replay_history(recorded, start, end):
    model = VentilationHistory()
    events = sorted(((max(start, s.last_updated.timestamp()), e, s)
                     for e, entries in recorded.items() for s in entries), key=lambda row: row[0])
    snapshot = {}
    index = 0
    heartbeat = None
    for now in range(int(start), int(end) + 1, 60):
        while index < len(events) and events[index][0] <= now:
            when, entity, state = events[index]
            snapshot[entity] = state
            if entity in HEARTBEAT:
                heartbeat = when
            index += 1
        reported = datetime.fromtimestamp(now, timezone.utc)
        states = {e: SimpleNamespace(state=s.state, attributes=s.attributes, last_reported=reported)
                  for e, s in snapshot.items()} if heartbeat is not None and now - heartbeat <= 360 else {}
        model.observe(states, now)
    return model


async def backfill(hass, end):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.history import get_significant_states

    start = end - 9 * 86400
    executor = get_instance(hass).async_add_executor_job
    recorded = await executor(partial(get_significant_states, hass, datetime.fromtimestamp(start, timezone.utc),
                                     datetime.fromtimestamp(end, timezone.utc), entity_ids=list(HISTORY_ENTITIES),
                                     include_start_time_state=True, significant_changes_only=False,
                                     minimal_response=False, no_attributes=False))
    return await hass.async_add_executor_job(replay_history, recorded, start, end)


def profile(runs, mode, outside, supply, inlet, now):
    nominal = PRESETS[mode][1]
    rows = [(abs(r.outside - outside)/6 + abs(r.supply - supply)/12 + abs(r.inlet - inlet)/4, r)
            for r in runs if r.mode == mode and 0 <= now - r.end <= 21 * 86400
            and abs(r.flow - nominal) <= nominal * .20]
    nearby = [row for distance, row in sorted(rows, key=lambda x: x[0])[:12] if distance <= 1.6]
    heat = [r for r in nearby if r.heat_per_hz > 0.]
    dhw = [r.dhw_per_hz for r in nearby if r.dhw_per_hz > 0.]
    observed = len(heat) >= 3
    recovery = median(r.heat_per_hz for r in heat) if observed else None
    spread = median(abs(r.heat_per_hz - recovery) for r in heat) / recovery if recovery else 1.
    return {'samples': len(heat), 'recovery_per_hz': recovery, 'spread': spread,
            'defrost': mean(r.defrost for r in heat) if observed else None,
            'dhw_per_hz': median(dhw) if len(dhw) >= 3 else None}


def split_slots(slots, *boundaries):
    for slot in slots:
        edges = [slot['start'], *sorted({b for b in boundaries if slot['start'] < b < slot['end']}), slot['end']]
        for start, end in zip(edges, edges[1:]):
            yield {**slot, 'start': start, 'end': end, 'dt': (end - start) / 3600}


def equivalent(candidate, baseline):
    limits = plan_limits([baseline], baseline['model'])
    comfort, water = Recovery.from_plan(candidate).misses(limits)
    if max(*comfort, water) > 1e-8:
        return False
    # Require comparable terminal energy so the fan change cannot buy savings
    # by spending heat already stored in the rooms or cylinder.
    tail, normal = candidate['steps'][-1], baseline['steps'][-1]
    return (all(tail[key] >= normal[key] - .10 for key in ('room1', 'room2'))
            and tail['water'] >= normal['water'] - .5)


def choose(candidates, price_exposure):
    baseline = candidates[0]['plan']
    cost = selection_key(baseline)[2]
    choices = [(cost, 0)]
    for mode, info in candidates.items():
        if mode == 0 or info.get('plan') is None or not info.get('confident'):
            continue
        plan = info['plan']
        other_cost = selection_key(plan)[2]
        # Allow an uncertainty margin for the fan-power estimate and for
        # scatter between comparable runs.
        margin = max(.10, price_exposure * .025, abs(cost) * max(.025, info['spread'] / 2))
        info['saving'] = cost - other_cost
        info['margin'] = margin
        info['equivalent'] = equivalent(plan, baseline)
        if info['equivalent'] and info['saving'] > margin:
            choices.append((other_cost, mode))
    return min(choices)[1]


def plan_slots(slots, context, now, earliest, model, min_hz, air_limit, evaluate, budget):
    """Compare a four-hour preset, then simulate recovery on Normal."""
    mode = context['active_mode']
    until = context['until']
    start = max(now, earliest, until)
    end = start + PERIOD
    options = context['options']
    reference_hz = model['frequency_reference_hz']
    inlet = context['inlet']
    inlet_offset = inlet - context['room']
    # The existing fitted loss already contains ventilation. Use typical
    # airflow in the capacity history as its reference until it is re-fitted.
    known_flows = [row['flow'] for row in context['capacity_samples']]
    reference_flow = median(known_flows) if known_flows else NORMAL_FLOW
    fan_max_kw = options.get('ventilation_fan_power_w', 140.) / 1000
    assessment = {'mode': 0, 'active_mode': mode, 'start': start, 'end': end,
                  'native_expires_at': until or None, 'candidates': []}
    boundaries = (until, start, end)
    original = list(split_slots(slots, *boundaries))

    def scenario(candidate, source):
        rows, profiles = [], []
        for slot in source:
            inside = start <= slot['start'] < end
            idx = mode if slot['start'] < until else candidate if inside else 0
            pct, nominal_flow = PRESETS[idx]
            supply = max(24., min(55., context['supply'] + .8 * (context['outside'] - slot['outdoor'])))
            fit = profile(context['runs'], idx, slot['outdoor'], supply, inlet, now)
            flow = nominal_flow
            cap = air_limit(idx, flow)
            if cap is None or cap < min_hz:
                return None, []
            default_heat = slot['sustained_heat_kw'] * cap / context['actual_max_hz']
            heating = fit['recovery_per_hz']
            duty = 1.
            if heating is not None:
                duty = max(.45, 1. - fit['defrost'])
                # Heat recovered from the air changes with load through Hz.
                # Both heat and compressor electricity are averaged over defrost.
                electrical_per_hz = .0161 + .000208 * (supply + 1.5 - 45)
                output = (heating + electrical_per_hz) * cap * duty
            else:
                output = default_heat
            row = {**slot, 'ventilation_mode': idx, 'ventilation_airflow_m3h': flow,
                   'ventilation_fan_kw': .025 + max(0., fan_max_kw - .025) * (pct / 100)**3,
                   'ventilation_loss_delta': AIR_HEAT * (flow - reference_flow),
                   'ventilation_inlet_offset': inlet_offset, 'ventilation_max_hz': cap,
                   'ventilation_duty': duty, 'sustained_heat_kw': max(.1, output),
                   'capacity_source': 'Observed ventilation performance' if heating is not None else slot['capacity_source']}
            if fit['dhw_per_hz'] is not None:
                electrical_per_hz = .0161 + .000208 * (model.get('dhw_supply_c', 55.) - 45)
                row['ventilation_dhw_heat_kw'] = (fit['dhw_per_hz'] + electrical_per_hz) * reference_hz
            rows.append(row)
            if inside:
                profiles.append(fit)
        return rows, profiles

    normal, _ = scenario(0, original)
    if normal is None:
        return slots, {**assessment, 'reason': 'Normal capacity cannot be estimated'}
    if start > now + 18*60 or slots[-1]['end'] < end:
        return normal, {**assessment, 'reason': 'Current four-hour preset is active' if until > now else
                        'A complete four-hour price and weather window is unavailable'}
    comparison_end = min(slots[-1]['end'], end + 7200)
    short = [s for s in split_slots(original, comparison_end) if s['end'] <= comparison_end + 1e-6]
    candidates = {}
    for idx in range(len(PRESETS)):
        rows, fits = scenario(idx, short)
        qualified = bool(fits) and all(f['recovery_per_hz'] is not None for f in fits)
        spread = max((f['spread'] for f in fits), default=1.)
        info = {'mode': idx, 'fan_percent': PRESETS[idx][0], 'flow_m3h': PRESETS[idx][1],
                'samples': min((f['samples'] for f in fits), default=0),
                'confident': qualified and spread <= .25, 'spread': spread}
        if rows is not None and budget.remaining() > 3.:
            info['plan'] = evaluate(rows, budget)
            info['cost'] = info['plan']['model_cost']
            if info['plan'].get('planning', {}).get('search_limited'):
                info['confident'] = False
        candidates[idx] = info
    exposure = sum(abs(s['price']) * s['dt'] for s in short if start <= s['start'] < end)
    best = choose(candidates, exposure) if candidates[0].get('plan') and candidates[0]['confident'] else 0
    assessment.update(mode=best, candidates=[{k: v for k, v in r.items() if k != 'plan'} for r in candidates.values()],
                      reason='Lower modelled electricity cost at equivalent comfort' if best else
                      'Normal is the lowest confident option')
    if best:
        selected, _ = scenario(best, original)
        return selected, assessment
    return normal, assessment
