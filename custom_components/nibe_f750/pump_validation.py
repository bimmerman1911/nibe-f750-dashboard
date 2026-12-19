"""Check the first simulated command against subsequent pump reports."""
from collections import Counter

from .engine import C1, DHW, SUPPLY, fresh, number
from .native_supply import FREQUENCY, INLINE, STATUSES
from .offset import DM
from .ventilation import observed_mode

SIGNALS = {'supply': (SUPPLY, 5., 90.), 'hz': (FREQUENCY, 0., 150.),
           'degree_minutes': (DM, -3000., 1000.)}


def prediction(plan):
    """Pick a real simulation boundary near 15 min, before controls can change."""
    groups = plan.get('_command_slices')
    if not groups or not groups[0]:
        return None
    rows = groups[0]
    start = rows[0]['start']
    end = min(rows, key=lambda row: abs(row['end'] - start - 900.))
    if not 600 <= end['end'] - start <= 960 or end.get('ventilation_mode') != rows[0].get('ventilation_mode'):
        return None
    return {'at': end['end'], 'offset': end['offset'], 'dhw': end['dhw_mode'],
            'fan': end.get('ventilation_mode'), 'predicted': {key: end[key] for key in SIGNALS}}


def observe(records, states, now):
    """Only score one report per signal and plan, with matching observed settings."""
    for record in reversed(records):
        check = record.get('outcomes', {}).get('pump_response')
        if not check or 'status' in check:
            continue
        start = record['generated_at']
        if now <= start:
            continue
        if now > check['at'] + 180 or now - check.get('last_check', start) > 180:
            check['status'] = 'missing reports'
            continue
        check['last_check'] = now
        if any(fresh(states.get(e), now) and any(word in states[e].state.lower()
               for word in ('defrost', 'avfrost')) for e in STATUSES):
            check['status'] = 'defrost'
            continue
        if now - start < 180:
            continue
        if not all(fresh(states.get(e), now) for e in (C1, DHW, INLINE)):
            check['status'] = 'missing settings'
            continue
        if (number(states[C1].state) != check['offset'] or states[DHW].state != check['dhw']
                or number(states[INLINE].state) != 0.
                or check['fan'] is not None and observed_mode(states, now) != check['fan']):
            check['status'] = 'different controls or inline heat'
            continue
        if now < check['at'] - 60:
            continue
        actual = {}
        for key, (entity, low, high) in SIGNALS.items():
            state = states.get(entity)
            value = number(state.state) if fresh(state, now) else None
            if value is None or not low <= value <= high:
                break
            at = state.last_reported.timestamp()
            if not start < at <= now or abs(at - check['at']) > 90:
                break
            actual[key] = [value, at]
        else:
            check.update(status='matched', actual=actual)


def summary(records):
    """Report signed prediction error and absolute error using distinct readings."""
    checks = [r['outcomes']['pump_response'] for r in records if r.get('outcomes', {}).get('pump_response')]
    matched = [check for check in checks if check.get('status') == 'matched']
    result = {'checks': dict(Counter(c.get('status', 'pending') for c in checks))}
    for key in SIGNALS:
        errors = {c['actual'][key][1]: c['predicted'][key] - c['actual'][key][0] for c in matched}
        count = len(errors)
        result[key] = {'reports': count, 'bias': sum(errors.values()) / count if count else None,
                       'mae': sum(map(abs, errors.values())) / count if count else None}
    return result
