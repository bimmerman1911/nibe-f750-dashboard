"""Compare low-price inline heating windows."""
import math

from .dhw import next_deadline
from .economics import EPSILON, Recovery, plan_limits, selection_key
from .engine import fresh, number
from .plan_costs import power_rows

CAP_ENTITY = 'select.vp_set_max_electrical_add'
STATUS_ENTITY = 'sensor.vp_int_elec_add_heat'
PRICE_QUARTER = 900
WINDOW_SECONDS = 960
VISIBLE_HORIZON = 12 * 3600
START_GRACE = 90
WRITE_INTERVAL = 902


def power_option(state, kw):
    for option in getattr(state, 'attributes', {}).get('options', ()):
        if isinstance(option, str) and number(option.lower().removesuffix('kw').strip()) == kw:
            return option
    return None


def supports_window(states, now, kw):
    cap = states.get(CAP_ENTITY)
    status = states.get(STATUS_ENTITY)
    return (fresh(cap, now) and fresh(status, now) and status.state in ('Off', 'Blocked', 'Active')
            and bool(power_option(cap, 0) and power_option(cap, kw)))


def trial_slots(slots, windows):
    """Split at permission boundaries while retaining the original prices."""
    boundaries = sorted({point for window in windows for point in window})
    for slot in slots:
        cuts = [slot['start'], *(p for p in boundaries if slot['start'] < p < slot['end']), slot['end']]
        for start, end in zip(cuts, cuts[1:]):
            yield {**slot, 'start': start, 'end': end, 'dt': (end - start) / 3600,
                   'inline_allowed': any(a <= start < b for a, b in windows)}


def needs_inline_heat(baseline):
    """Check the room floor and the separate hot-water reserves."""
    model = baseline['model']
    room_min = model.get('inline_room_min_c', model['room_min_c'])
    return baseline['morning_shortfall'] >= .5 or any(
        min(s['room1'], s['room2']) < room_min or s['water'] <= model['tank_min_c'] - .1
        for s in baseline['steps'])


def candidate_windows(slots, baseline, now, earliest, horizon_end, follow_up=False):
    """Order reachable quarters by duration-weighted price, before a shortfall."""
    model = baseline['model']
    room_min = model.get('inline_room_min_c', model['room_min_c'])
    shortfall_at = next((s['end'] for s in baseline['steps']
                         if min(s['room1'], s['room2']) < room_min
                         or s['water'] < model['tank_min_c']), None)
    if shortfall_at is None and baseline['morning_shortfall'] > .05:
        shortfall_at = next_deadline(now, model['timezone'])
    if shortfall_at is None:
        return
    # If recovery is already needed, still consider upcoming opportunities.
    cutoff = horizon_end if follow_up else max(shortfall_at, now + 2 * 3600)
    first = math.ceil(max(now, earliest) / PRICE_QUARTER) * PRICE_QUARTER
    last = min(cutoff, horizon_end - WINDOW_SECONDS)
    windows = []
    for start in range(first, int(last) + 1, PRICE_QUARTER):
        end = start + WINDOW_SECONDS
        energy_price = sum(s['price'] * max(0., min(end, s['end']) - max(start, s['start']))
                           for s in slots) / WINDOW_SECONDS
        windows.append((energy_price, start, end))
    for _, start, end in sorted(windows):
        yield start, end


def add_window(windows, candidate):
    """Group adjacent quarters and leave time to close and reopen separate runs."""
    combined = []
    for start, end in sorted([*windows, candidate]):
        if combined:
            last_start, last_end = combined[-1]
            if start < last_end:
                combined[-1] = (last_start, max(last_end, end))
                continue
            if start < last_end + WRITE_INTERVAL + START_GRACE:
                return None
        combined.append((start, end))
    return combined if combined != windows else None


def improves(before, after):
    violation, morning = before['constraint_violation_score'], before['morning_shortfall']
    after_violation, after_morning = after['constraint_violation_score'], after['morning_shortfall']
    # Preserve other reserves and ignore numerical differences between replays.
    return (after_violation < violation - 1e-5 and after_morning <= morning + .02
            or after_violation <= violation + 1e-6 and after_morning < morning - .05)


def describe_plan(windows, prediction, kw, horizon_end):
    runs = []
    activity = []
    for start, end in windows:
        energy = cost = 0.
        draw = []
        for step in prediction['steps']:
            if step['inline_kw'] <= 0 or step['end'] <= start or step['start'] >= end:
                continue
            for part in step.get('activity', [step]):
                a, b = max(start, part['start']), min(end, part['end'])
                power = part['inline_kw']
                if a < b and power > 0:
                    kwh = power * (b - a) / 3600
                    energy += kwh
                    cost += kwh * step['price']
                    draw.append({'start': a, 'end': b, 'inline_kw': power, 'action': part.get('action', 'heat')})
        if energy >= .02:
            runs.append({'start': start, 'end': end, 'kw': kw,
                         'estimated_kwh': energy, 'estimated_cost': cost})
            activity.extend(draw)
    return {'windows': runs, 'horizon_end': horizon_end, 'activity': activity,
            'power_steps': power_rows(prediction['steps'])} if runs else None


def compare_windows(slots, baseline, now, earliest, kw, replay, budget, preferred=None):
    """Build a useful low-price plan, or recheck only an imminent window."""
    if not needs_inline_heat(baseline):
        return None
    model = baseline['model']

    horizon_end = min(slots[-1]['end'], now + VISIBLE_HORIZON)
    # If the compressor already reaches the room and water targets, optional
    # resistance heat must compete against that recovery on cost. A faster
    # trial cannot create an earlier deadline and thereby require itself.
    limits = None
    if 'recovery' in baseline:
        recovery = Recovery.from_plan(baseline)
        if recovery.end_deficit_c <= EPSILON and recovery.morning_shortfall_c <= EPSILON:
            planned = baseline.get('planning', {}).get('recovery_limits')
            limits = Recovery(**planned) if planned else plan_limits((baseline,), model)

    def cheapest(candidates):
        goals = limits if limits is not None else plan_limits((plan for _, plan in candidates), model)
        return min(candidates, key=lambda candidate: (selection_key(candidate[1], goals, baseline.get('heat_balance')),
                                                       len(candidate[0])))

    if preferred is not None:
        windows = [(w['start'], w['end']) for w in preferred['windows']
                   if w['kw'] == kw and max(now, earliest) < w['start'] + START_GRACE
                   and w['end'] <= horizon_end]
        if not windows or budget.remaining() < .35:
            return None
        trial = replay(list(trial_slots(slots, windows)), kw)
        if improves(baseline, trial) and cheapest([((), baseline), (windows, trial)])[0]:
            return describe_plan(windows, trial, kw, preferred['horizon_end'])
        return None

    windows = []
    current = baseline
    attempted = set()
    evaluated = [((), baseline)]
    ranked_quarters = list(candidate_windows(slots, baseline, now, earliest, horizon_end, follow_up=True))

    def evaluate(candidate):
        attempted.add(tuple(candidate))
        trial = replay(list(trial_slots(slots, candidate)), kw)
        if trial['inline_kwh'] >= .02 and improves(baseline, trial):
            item = (candidate, trial)
            evaluated.append(item)
            return item
        return None

    # Bound the RPi work. Each addition is evaluated with all earlier choices
    # so successive quarters cover the remaining shortfall. Save time for
    # replacing a separated run with an adjacent cheaper quarter.
    while len(attempted) < 18 and budget.remaining() >= .35:
        children = []
        checks = 0
        ordered = list(candidate_windows(slots, current, now, earliest, horizon_end, follow_up=bool(windows)))
        adjacent = [w for w in ordered if any(w[0] < e and w[1] > s for s, e in windows)]
        if not windows and ordered:
            start, end = ordered[0]
            adjacent = [(start, end + extra * PRICE_QUARTER) for extra in (1, 3)
                        if end + extra * PRICE_QUARTER <= horizon_end]
            # Test later bargains on their own before committing to an early
            # run. The full replay checks any room or hot-water shortfall.
            ordered = list(dict.fromkeys([ordered[0], *ranked_quarters[:3], *ordered[1:]]))
        for candidate in dict.fromkeys([*ordered[:1], *adjacent[:2], *ordered[1:]]):
            budget.check_cancelled()
            if len(attempted) >= 18 or checks >= 6 or budget.remaining() < .35:
                break
            combined = add_window(windows, candidate)
            if combined is None or tuple(combined) in attempted:
                continue
            checks += 1
            result = evaluate(combined)
            if result and improves(current, result[1]):
                children.append(result)
        if not children:
            break
        windows, current = cheapest(children)
        if current['constraint_violation_score'] <= 1e-8 and current['morning_shortfall'] <= 1e-8:
            break

    # Greedy additions can strand a pricier separate run. Compare removing
    # each run and spending its time next to one of the remaining runs.
    windows, current = cheapest(evaluated)
    if not windows and len(evaluated) > 1:
        windows, current = cheapest(evaluated[1:])
    for removed in reversed(windows):
        surviving = [w for w in windows if w != removed]
        if not surviving:
            break
        options = [surviving]
        adjacent = [w for w in ranked_quarters if any(w[0] < e and w[1] > s for s, e in surviving)]
        for quarter in adjacent:
            grown = add_window(surviving, quarter)
            if grown:
                options.append(grown)
        for candidate in options:
            budget.check_cancelled()
            if len(attempted) >= 24 or budget.remaining() < .35:
                break
            if tuple(candidate) not in attempted:
                evaluate(candidate)
        if len(attempted) >= 24 or budget.remaining() < .35:
            break
    windows, current = cheapest(evaluated)
    return describe_plan(windows, current, kw, horizon_end) if windows else None
