"""Offline decision replay. No HA, myUplink, network or live solver access."""
from datetime import datetime, timezone
from math import isclose
from types import SimpleNamespace

from . import dhw_plan, joint
from .economics import Recovery, plan_limits, publish_recovery, selection_key
from .evidence import selection, unpack
from .market import Market
from .space_heat import Table


class RecordedBudget:
    """Repeat the work completed on the host, independent of replay CPU speed."""
    def __init__(self, work):
        self.trace = self
        self.checks = iter(work['checks'])
        self.proposals = iter(work['proposals'])
        self.left = 0

    def remaining(self):
        # Internal cancellation guards only. All selection branches use checkpoint.
        return 100.

    def check_cancelled(self):
        pass

    check = check_cancelled

    def checkpoint(self, value):
        if not self.left:
            row = next(self.checks, None)
            if not row or row[1] < 1:
                raise ValueError('Replay exceeded the recorded evaluation budget')
            self.value, self.left = row
        if isinstance(self.value, bool) != isinstance(value, bool):
            raise ValueError('Replay diverged at a planning budget check')
        self.left -= 1
        return self.value

    def solve(self, _solver):
        proposal = next(self.proposals, None)
        if proposal is None:
            raise RuntimeError('Missing recorded solver proposal')
        if 'error' in proposal:
            raise RuntimeError(proposal['error'])
        rows = proposal['schedule']
        return (joint.HeatSchedule(tuple(map(tuple, rows))) if rows is not None else None), proposal['info']

    def verify(self):
        if self.left or next(self.checks, None) or next(self.proposals, None):
            raise ValueError('Replay ended before the recorded work was completed')


def restore(states, now):
    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc) if t is not None else None
    return {key: SimpleNamespace(entity_id=key, state=row['value'], attributes=row['attributes'],
                                 last_reported=stamp(now-row['age_s']) if row['age_s'] is not None else None,
                                 last_changed=stamp(row['changed'])) for key, row in states.items()}


def first_move(plan):
    return next((cmd for cmd in plan['commands'] if not cmd['locked']), None)


def constraint(plan, limits, reference):
    """Report the first failing component in the planner's recovery order."""
    measured = Recovery.from_plan(plan)
    for field in ('rms_deficit_c', 'worst_deficit_c', 'end_deficit_c',
                  'last_deficit_hours', 'morning_shortfall_c'):
        actual, bound = getattr(measured, field), getattr(limits, field)
        if actual > bound:
            return {'constraint': field, 'actual': actual, 'limit': bound}
    extra = selection_key(plan, limits, reference)[1][1]
    if extra > 0:
        return {'constraint': 'additional_cold_room_deficit_c', 'actual': extra, 'limit': 0.}
    return None


def comparisons(selected, slots, args):
    """Simulate three fixed alternatives with the same weather, locks and fan."""
    writable = first_move(selected)
    if not writable:
        return [{'name': name, 'first_constraint': {'constraint': 'write_gate'}}
                for name in ('steady', 'immediate', 'delayed')]
    def trial(offset, until):
        edited = [{**cmd, 'offset': offset} if not cmd['locked'] and cmd['start'] < until else cmd
                  for cmd in selected['commands']]
        return joint._search(slots, **args, strategy='previous', width=1, incumbent={'commands': edited})

    reference = None
    if any('sustained_heat_kw' in s for s in slots):
        reference = joint._search(slots, **args, strategy='capacity', width=1)['heat_balance']
    limits = Recovery(**selected['planning']['recovery_limits'])
    winner_rank = selection_key(selected, limits, reference)
    levels = selected['planning']['initial_state']['offset_grid']
    # Keep the selected tail and DHW requests for the two targeted edits.
    # Actual production still depends on the native supply and DM response.
    alternatives = [('steady', None, joint._search(slots, **args, strategy='steady', width=4)),
                    ('immediate', levels[-1], trial(levels[-1], writable['end'])),
                    ('delayed', levels[0], trial(levels[0], writable['start'] + 3600))]
    result = []
    for name, requested, plan in alternatives:
        rank = selection_key(plan, limits, reference)
        failed = constraint(plan, limits, reference)
        move = first_move(plan)
        if requested is not None and move['offset'] != requested:
            guard = ('secondary_balance' if move.get('capacity_balance') else
                     'sustained_capacity' if move.get('protect_heating_capacity') else
                     'direction_commitment_or_supply_guard')
            failed = {'constraint': guard, 'requested': requested, 'permitted': move['offset']}
        elif name == 'immediate' and move['action'] == 'dhw':
            failed = {'constraint': 'hot_water_priority'}
        same = all(move[k] == writable[k] for k in ('offset','dhw_mode'))
        outcome = ('constrained' if failed else 'same score' if rank == winner_rank else
                   'better in offline comparison' if rank < winner_rank else
                   'higher cost including reserve' if rank[2] > winner_rank[2] else
                   'higher comfort risk' if rank[3] > winner_rank[3] else
                   'more inline heat' if rank[4] > winner_rank[4] else 'higher control penalty')
        result.append({'name': name, 'first_move': move, 'same_first_settings': same,
                       'first_constraint': failed, 'outcome': outcome, 'cost_sek': plan['model_cost'],
                       'cost_difference_sek': None if failed else plan['model_cost'] - selected['model_cost'],
                       'objective_difference_sek': None if failed else rank[2] - winner_rank[2]})
    return result


def matches(actual, expected):
    return (all(actual[key] == expected[key] for key in ('commands', 'reason', 'strategy', 'recovery_deadline'))
            and len(actual['score']) == len(expected['score'])
            and all(isclose(a, b, abs_tol=1e-8, rel_tol=1e-9)
                    for a, b in zip(actual['score'] + [actual['electricity_sek']],
                                    expected['score'] + [expected['electricity_sek']])))


def replay(entry):
    """Re-run search and ranking without feeding the winning commands back in."""
    data = unpack(entry)
    now = data['at']
    states = restore(data['inputs'], now)
    model = data['model']
    gate = data['command_not_before']
    work = data['work']
    budget = RecordedBudget(work)
    fan_expansions = []
    if data['planner'] == 'dhw':
        selected = initial = dhw_plan.plan(data['base_slots'], states, now, model, gate, budget)
        other = []
    else:
        model['_market'] = Market(data['base_slots'], data['recovery_hz'])
        model['_space_heat_tables'] = {flow: Table(cells, (), steady)
                                       for flow, cells, steady in data['tables']}
        response = data['response']
        args = dict(states=states, now=now, model=model, response=response,
                    min_hz=data['min_hz'], max_hz=data['max_hz'], command_not_before=gate,
                    emitter=response.get('emitter'))
        initial = joint.plan(data['stages'][0], **args, budget=budget,
                             incumbent=data['incumbent'], optimise_dispatch=True)
        selected = initial
        deadline = initial['planning']['recovery_deadline']
        for slots in data['stages'][1:]:
            selected = joint._search(slots, **args, budget=budget, width=1,
                                     strategy='previous', incumbent=selected)
            fan_expansions.append(selected['planning']['expanded'])
            limits = plan_limits([selected], selected['model'], now=now, deadline=deadline)
            publish_recovery(selected, limits, now)
            if (updated := selected['planning']['recovery_deadline']) is not None:
                deadline = min(deadline, updated) if deadline is not None else updated
        other = comparisons(selected, data['stages'][-1], args)
    budget.verify()
    actual = selection(selected)
    count = initial['planning'].get('total_expanded', initial['planning']['expanded'])
    return {'plan_id': entry['plan_id'], 'generated_at': now, 'version': data['version'],
            'matches': (matches(actual, data['selected']) and matches(selection(initial), data['initial_selection'])
                        and count == work.get('total_expanded', work['expanded'])
                        and fan_expansions == work['fan_replay_expansions']),
            'fan_replay_expansions': fan_expansions, 'budget_limited': work.get('search_limited', False),
            'expanded': count, 'initial_strategy': initial['planning']['strategy'],
            'first_interval': selected['commands'][0], 'first_writable': first_move(selected),
            'reason': actual['reason'], 'score': actual['score'], 'cost_sek': actual['electricity_sek'],
            'comparisons': other, 'fan_blocks': (data.get('ventilation') or {}).get('blocks', []),
            'inline_windows': data['inline_windows']}
