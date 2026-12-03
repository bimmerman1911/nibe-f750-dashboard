"""Hourly F750 preset decisions and observed sensible heat recovery."""
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from math import isfinite
from statistics import mean, median
from types import SimpleNamespace

from .air_limit import FLOW, INLET, airflow
from .building import AIR_HEAT, BT1, CONDENSER, FREQUENCY, HEARTBEAT, OUTLET, STATUS
from .economics import Recovery, plan_limits, room_heat_shortfall, selection_key
from .engine import PRIORITY, SUPPLY, fresh, number

FAN_SPEED = 'sensor.vp_exhaust_air_fan_speed'
BS1 = 'sensor.vp_value_air_velocity_sensor_bs1'
PERIOD = 3600
NATIVE_PERIOD = 4 * 3600
MINIMUM_MODE = 1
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


def native_expiry(lease, now):
    # Older stores used the four-hour native return for both expiries.
    expiry = number(lease.get('native_expires_at', lease.get('until'))) if lease.get('mode') else None
    return expiry if expiry is not None and 0 < expiry <= now + NATIVE_PERIOD else 0.


def owned_preset(actual, lease, now):
    return bool(actual and actual == lease.get('mode') and native_expiry(lease, now))


def hourly_choice(actual, now, lease, forecast, enabled):
    choice = forecast.get('ventilation', {})
    start, end = number(choice.get('start')), number(choice.get('end'))
    if (enabled and (actual == 0 or owned_preset(actual, lease, now))
            and (actual != lease.get('mode') or now >= lease_end(lease, now))
            and choice.get('committable') and choice.get('mode') in range(5) and start is not None
            and 0 <= now - start <= 180 and end == start + PERIOD):
        return choice
    return None


def requested_mode(actual, now, lease, choice):
    expiry = native_expiry(lease, now)
    if choice:
        mode = choice['mode']
        if mode != actual or (mode and expiry < choice['end'] - 60):
            return mode
    # Allow a poll for the native return, then restore an owned preset if its
    # timer did not switch it back. A manually selected speed is left alone.
    if owned_preset(actual, lease, now) and now >= expiry + 180:
        return 0
    return None


def coasting_hour(steps, start, end):
    """Require a full hour with no space-heat activity. DHW counts as coast."""
    covered = 0.
    for step in steps:
        if step['end'] <= start or step['start'] >= end:
            continue
        for event in step.get('activity', [step]):
            seconds = min(end, event['end']) - max(start, event['start'])
            if seconds <= 1e-4:
                continue
            if event['action'] not in ('off', 'dhw'):
                return False
            covered += seconds
    return covered >= end - start - 1e-3


def apply_coasting(slots, assessment, forecast, minimum_slots, *, first_only=False):
    blocks = assessment.get('blocks', ())
    coast = []
    updated = []
    for block in blocks:
        start, end = block['start'], block['end']
        if (start >= assessment['start'] and end - start == PERIOD
                and (not first_only or start == assessment['start'])
                and start in minimum_slots and coasting_hour(forecast['steps'], start, end)):
            if block['mode'] != MINIMUM_MODE:
                coast.append(start)
            block = {**block, 'mode': MINIMUM_MODE, 'fan_percent': PRESETS[MINIMUM_MODE][0], 'coasting': True}
        updated.append(block)
    first = next((block for block in updated if block['start'] == assessment['start']), None)
    if first and first.get('coasting'):
        assessment = {**assessment, 'mode': MINIMUM_MODE, 'coast_override': True,
                      'reason': 'Minimum ventilation during planned space-heating coast'}
    assessment = {**assessment, 'blocks': updated}
    if not coast:
        return slots, assessment
    replacements = {row['start']: row for start in coast for row in minimum_slots[start]}
    return [replacements.get(row['start'], row) for row in slots], assessment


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
    if ('heat_balance' in candidate and 'heat_balance' in baseline
            and room_heat_shortfall(candidate['heat_balance'], baseline['heat_balance']) > 0.):
        return False
    # Require comparable terminal energy so the fan change cannot buy savings
    # by spending heat already stored in the rooms or cylinder.
    tail, normal = candidate['steps'][-1], baseline['steps'][-1]
    return (all(tail[key] >= normal[key] - .10 for key in ('room1', 'room2'))
            and tail['water'] >= normal['water'] - .5)


def plan_slots(slots, context, now, earliest, model, min_hz, air_limit, evaluate, budget):
    """Simulate complete preset sequences and retain a small, diverse set of continuations."""
    active = context['active_mode']
    until = context['until']
    native_until = context.get('native_expires_at', until)
    start = max(now, earliest, until)
    horizon = slots[-1]['end']
    starts = [start + i * PERIOD for i in range(max(0, int((horizon - start + 1e-6) // PERIOD)))]
    end = start + PERIOD
    inlet = context['inlet']
    building = model.get('building_heat_loss', {})
    reference_flow = building.get('reference_airflow_m3h')
    inlet_offset = 0.
    if reference_flow is None:
        # A model without a normalised HLC contains its historical ventilation.
        known_flows = [row['flow'] for row in context['capacity_samples']]
        reference_flow = median(known_flows) if known_flows else NORMAL_FLOW
        inlet_offset = inlet - context['room']
    fan_max_kw = context['options'].get('ventilation_fan_power_w', 140.) / 1000
    reference_hz = model['frequency_reference_hz']
    assessment = {'mode': 0, 'active_mode': active, 'start': start, 'end': end,
                  'native_expires_at': native_until if active and native_until else None,
                  'committable': False, 'candidates': []}
    original = list(split_slots(slots, native_until, *starts, start + len(starts) * PERIOD))
    caps = [air_limit(idx, flow) for idx, (_, flow) in enumerate(PRESETS)]
    observed = [[] for _ in PRESETS]
    for run in context['runs']:
        observed[int(run.mode)].append(run)

    def preset_slots(idx, source, *, fallback=False):
        if not source:
            return [], []
        percent, flow = PRESETS[idx]
        cap = caps[idx]
        if cap is None or cap < min_hz:
            if not fallback:
                return None, []
            cap = max(min_hz, context['actual_max_hz'] * min(1., flow / PRESETS[active][1]))
        rows, fits = [], []
        for slot in source:
            supply = max(24., min(55., context['supply'] + .8 * (context['outside'] - slot['outdoor'])))
            fit = profile(observed[idx], idx, slot['outdoor'], supply, inlet, now)
            heating = fit['recovery_per_hz']
            duty = 1.
            if heating is not None:
                duty = max(.45, 1. - fit['defrost'])
                electrical_per_hz = .0161 + .000208 * (supply + 1.5 - 45)
                output = (heating + electrical_per_hz) * cap * duty
            else:
                output = slot['sustained_heat_kw'] * cap / context['actual_max_hz']
            row = {**slot, 'ventilation_mode': idx, 'ventilation_airflow_m3h': flow,
                   'ventilation_fan_kw': .025 + max(0., fan_max_kw - .025) * (percent / 100)**3,
                   'ventilation_loss_delta': AIR_HEAT * (flow - reference_flow),
                   'ventilation_inlet_offset': inlet_offset, 'ventilation_max_hz': cap,
                   'ventilation_duty': duty, 'sustained_heat_kw': max(.1, output),
                   'capacity_source': 'Observed ventilation performance' if heating is not None else slot['capacity_source']}
            if fit['dhw_per_hz'] is not None:
                electrical_per_hz = .0161 + .000208 * (model.get('dhw_supply_c', 55.) - 45)
                row['ventilation_dhw_heat_kw'] = (fit['dhw_per_hz'] + electrical_per_hz) * reference_hz
            rows.append(row)
            fits.append(fit)
        return rows, fits

    head = [s for s in original if s['start'] < start]
    head_slots, _ = preset_slots(active, [s for s in head if s['start'] < native_until], fallback=True)
    bridge, _ = preset_slots(0, [s for s in head if s['start'] >= native_until], fallback=True)
    tail, _ = preset_slots(0, [s for s in original if s['start'] >= start + len(starts) * PERIOD], fallback=True)
    variants, info, prices, minimum_slots = [], [], [], {}
    for begin in starts:
        block = [s for s in original if begin <= s['start'] < begin + PERIOD]
        rows, options = {}, {}
        for idx, (percent, flow) in enumerate(PRESETS):
            rows[idx], fits = preset_slots(idx, block, fallback=idx == 0)
            spread = max((fit['spread'] for fit in fits), default=1.)
            options[idx] = {'mode': idx, 'fan_percent': percent, 'flow_m3h': flow,
                            'samples': min((fit['samples'] for fit in fits), default=0),
                            'confident': bool(fits) and spread <= .25
                            and all(fit['recovery_per_hz'] is not None for fit in fits), 'spread': spread}
        minimum_slots[begin] = rows[MINIMUM_MODE]
        if minimum_slots[begin] is None:
            minimum_slots[begin], _ = preset_slots(MINIMUM_MODE, block, fallback=True)
        variants.append(rows)
        info.append(options)
        prices.append(sum(abs(s['price']) * s['dt'] for s in block))

    def scenario(modes):
        return [*head_slots, *bridge,
                *(slot for idx, mode in enumerate(modes) for slot in variants[idx][mode]), *tail]

    def display(modes):
        blocks = []
        if head_slots:
            blocks.append({'start': now, 'end': head_slots[-1]['end'], 'mode': active, 'committed': True})
        if bridge:
            blocks.append({'start': bridge[0]['start'], 'end': bridge[-1]['end'], 'mode': 0, 'committed': False})
        for begin, mode in zip(starts, modes):
            blocks.append({'start': begin, 'end': begin + PERIOD, 'mode': mode, 'committed': False})
        if tail:
            blocks.append({'start': tail[0]['start'], 'end': horizon, 'mode': 0, 'committed': False})
        return [{**block, 'fan_percent': PRESETS[block['mode']][0]} for block in blocks]

    normal = (0,) * len(starts)
    normal_slots = scenario(normal)
    reference_slots = normal_slots
    if active and native_until > start:
        # A standalone thermostat leaves the active fan preset to expire
        # at the pump's native timer, even after the next hourly review.
        temporary, _ = preset_slots(active, [s for s in original if s['start'] < native_until], fallback=True)
        default, _ = preset_slots(0, [s for s in original if s['start'] >= native_until], fallback=True)
        reference_slots = temporary + default
    assessment['_normal_slots'] = reference_slots
    if not starts:
        return normal_slots, {**assessment, 'blocks': display(normal),
                                  'committable': start < horizon,
                                  'reason': 'A complete hourly price and weather window is unavailable'}, {}
    if not context.get('compare_presets', True):
        return normal_slots, {**assessment, 'blocks': display(normal), 'committable': True,
                                  'reason': 'Waiting for an exhaust-air reading for preset comparison'}, minimum_slots

    plans = {}
    limited = False

    def test(modes):
        nonlocal limited
        if modes not in plans:
            if budget.remaining() <= 3.:
                limited = True
                return
            plan = evaluate(scenario(modes), budget)
            if plan.get('planning', {}).get('search_limited'):
                limited = True
                return
            plans[modes] = plan

    # First compare every preset over the full horizon with Normal thereafter.
    # Later rounds vary one more block, retaining a Normal-first branch and
    # other low-cost paths that leave different amounts of stored heat.
    for idx in range(len(PRESETS)):
        if variants[0][idx] is not None:
            test((idx, *normal[1:]))
    roots_compared = all(variants[0][idx] is None or (idx, *normal[1:]) in plans
                         for idx in range(len(PRESETS)))
    beam = [modes for modes in plans if modes[0] == 0 or
            (info[0][0]['confident'] and info[0][modes[0]]['confident'])]
    base_loss = building.get('heat_loss_kw_per_k', building.get('effective_heat_loss_kw_per_k',
                                                               model.get('heat_loss_kw_per_k', .1)))

    def shortlist(depth):
        # Screen later branches with a cheap steady-load estimate, then use
        # the full room, DHW and compressor simulation to score their paths.
        def steady_cost(idx):
            cost = 0.
            for row in variants[depth][idx]:
                lift = max(0., context['room'] - row['outdoor'])
                loss = base_loss * lift + row['ventilation_loss_delta'] * (lift + inlet_offset)
                load = max(0., loss - model.get('internal_gain_kw', 0.))
                capacity = row['sustained_heat_kw']
                power = .015 * row['ventilation_max_hz'] * row['ventilation_duty']
                energy = row['ventilation_fan_kw'] + power * min(1., load/capacity) + max(0., load-capacity)
                cost += row['dt'] * row['price'] * energy
            return cost

        capable = (idx for idx in range(1, len(PRESETS)) if info[depth][idx]['confident'])
        return sorted(capable, key=steady_cost)[:2] if info[depth][0]['confident'] else []

    for depth in range(1, len(starts)):
        if limited or not beam:
            break
        limits = plan_limits([plans[key] for key in beam], model)
        pool = sorted(beam, key=lambda key: selection_key(plans[key], limits))
        retained = [next(key for key in pool if key[0] == 0)]
        alternative = next((key for key in pool if key[0]), None)
        if alternative is not None:
            retained.append(alternative)
        retained.extend([key for key in pool if key not in retained][:3-len(retained)])
        beam = retained.copy()
        for idx in shortlist(depth):
            for modes in retained:
                proposal = (*modes[:depth], idx, *modes[depth+1:])
                test(proposal)
                if proposal in plans:
                    beam.append(proposal)
            if limited:
                break

    # Compare the immediate choice with the best reachable continuation that
    # leaves the first block on Normal, rather than assuming Normal forever.
    selected = normal
    baseline = plans.get(normal)
    normal_first = normal
    if baseline is not None:
        equivalent_normal = [key for key, plan in plans.items() if key[0] == 0 and equivalent(plan, baseline)]
        if equivalent_normal:
            normal_first = min(equivalent_normal, key=lambda key: selection_key(plans[key])[2])
        baseline = plans[normal_first]
        selected = normal_first
    stats = [dict(row) for row in info[0].values()]
    if baseline is not None:
        base_cost = selection_key(baseline)[2]
        stats[0].update(cost=baseline['model_cost'], sequence=list(normal_first))
        viable = []
        for idx in range(1, len(PRESETS)):
            paths = [key for key in plans if key[0] == idx]
            if not paths:
                continue
            comparable = [key for key in paths if equivalent(plans[key], baseline)]
            path = min(comparable or paths, key=lambda key: selection_key(plans[key])[2])
            plan = plans[path]
            changed = [i for i, mode in enumerate(path) if mode != normal_first[i]]
            spread = max((info[i][path[i]]['spread'] for i in changed if path[i]), default=0.)
            exposure = sum(prices[i] for i in changed)
            total_exposure = sum(prices)
            cost_share = abs(base_cost) * exposure / total_exposure if total_exposure else 0.
            margin = max(.025, exposure * .025, cost_share * max(.025, spread / 2))
            score = selection_key(plan)[2]
            saving = base_cost - score
            stats[idx].update(cost=plan['model_cost'], sequence=list(path), equivalent=bool(comparable),
                              saving=saving, margin=margin)
            if (roots_compared and info[0][0]['confident'] and info[0][idx]['confident']
                    and comparable and saving > margin):
                viable.append((score, path))
        if viable:
            selected = min(viable)[1]
    assessment.update(mode=selected[0], committable=True, blocks=display(selected), candidates=stats,
                      evaluated_sequences=len(plans), search_limited=limited,
                      reason='Lower modelled electricity cost at equivalent comfort' if selected[0] else
                      'Normal is the lowest confident option')
    return normal_slots if selected == normal else scenario(selected), assessment, minimum_slots
