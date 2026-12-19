"""Full-trajectory command timing improvements; never moves chart data alone."""
from .dispatch import heating_energy
from .work import has_time


def _windows(result, slots):
    commands=result['commands'];windows=[]
    for width in (2,4,8):
        for i in range(0,len(commands),max(1,width//2)):
            rows=commands[i:i+width]
            if not rows or any(c.get('locked') for c in rows):continue
            energy = heating_energy(s for group in result['_command_slices'][i:i+width] for s in group)
            if energy.available_seconds:
                windows.append((i, i+len(rows), energy))
    return windows


def transfers(result, slots, levels):
    """Lower expensive demand and raise cheaper demand as one coupled edit.

    Try both earlier preheating and later recovery. Offset leads are simulated
    explicitly: native degree minutes determine when the compressor responds.
    """
    commands=result['commands'];windows=_windows(result,slots)
    pairs=[]
    for a in windows:
        for b in windows:
            source, destination = a[2], b[2]
            if source.electricity_kwh <= .01 or not (a[1]<=b[0] or b[1]<=a[0]):continue
            difference = source.cost/source.electricity_kwh - destination.price_seconds/destination.available_seconds
            if difference < .05:continue
            opportunity=difference*source.electricity_kwh/max(1,a[1]-a[0])
            pairs.append((opportunity,a,b))
    pairs.sort(key=lambda p:p[0],reverse=True)
    # Round-robin among opportunities: one long window must not consume the
    # entire allowance before a different price boundary is tested.
    for lead in (0,2,4):
        for _,a,b in pairs[:12]:
            for amount in (4.,20.):
                lower=set(range(max(0,a[0]-lead),a[1]))
                raise_=set(range(max(0,b[0]-lead),b[1]))
                if lower & raise_:continue
                edited=[dict(c) for c in commands]
                for i in lower|raise_:
                    c=edited[i]
                    if c.get('locked'):continue
                    wanted=c['offset']+(-amount if i in lower else amount)
                    c['offset']=min(levels,key=lambda v:abs(v-wanted))
                yield edited


def blocks(result, levels):
    """Repair or remove demand anywhere, including early restart commands."""
    commands=result['commands']
    # Several low offsets can all clip to the same minimum supply. A small
    # offset edit then cannot move a stop. Also test relocating the whole
    # initial setback, keeping DHW, time slots and locked settings in place.
    first = next((i for i, c in enumerate(commands) if not c.get('locked')), len(commands))
    stop = first
    while stop < len(commands) and commands[stop]['offset'] == levels[0]:
        stop += 1
    width = stop - first
    if width:
        starts = range(len(commands) - width, stop - 1, -width)
        for i in starts[::max(1, (len(starts) + 11) // 12)]:
            if any(c.get('locked') for c in commands[i:i+width]):
                continue
            edited = [dict(c) for c in commands]
            for a, b in zip(edited[first:stop], edited[i:i+width]):
                a['offset'], b['offset'] = b['offset'], a['offset']
            yield edited
    for width in (4,2,1,8):
        # Both directions across the complete horizon before trying finer edits.
        for amount in (4.,-4.):
            for i in range(0,len(commands),max(1,width//2)):
                edited=[dict(c) for c in commands]
                for c in edited[i:i+width]:
                    if not c.get('locked'):
                        c['offset']=min(levels,key=lambda v:abs(v-c['offset']-amount))
                yield edited


def improve(seed, slots, levels, evaluate, key, budget=None, max_evaluations=256, alternatives=()):
    """Accept only complete replays improving the same constrained objective.

    Fixed passes bound CPU work. Budget exhaustion leaves the best fully
    evaluated schedule intact and is reported, never called an optimality proof.
    All edits retain command timestamps, the cloud gate, DHW modes and locks.
    """
    best=seed;attempts=0;accepted=0;stopped=False;log=[];expanded=0;rejected=[]
    signature=lambda commands:tuple((c['offset'],c['dhw_mode']) for c in commands)
    seen={signature(seed['commands'])}
    def phases():
        # Repair several starting paths before committing to one trajectory.
        # A prefix-ranked winner can otherwise hide a cheaper repairable plan.
        for origin in alternatives:
            if origin is not seed:yield 'restart-repair',origin,blocks(origin,levels),24
        for turn in range(4):
            before=accepted
            yield 'price-transfer',best,transfers(best,slots,levels),48
            yield 'offset-timing',best,blocks(best,levels),48
            if accepted==before:break
    for name,origin,edits,allowance in phases():
        previous_best=best;winner=best;count=0
        for commands in edits:
            if budget:
                budget.check_cancelled()
                if not has_time(budget, .25):stopped=True;break
            if attempts>=max_evaluations:stopped=True;break
            sig=signature(commands)
            if sig in seen:continue
            seen.add(sig)
            candidate=evaluate(commands);attempts+=1;count+=1
            expanded+=candidate['planning']['expanded']
            if candidate['model_cost']<previous_best['model_cost'] and key(candidate)>=key(previous_best):
                rejected.append({'kind':name,'cost':candidate['model_cost'],
                    'violation':candidate['constraint_violation_score'],
                    'morning_shortfall':candidate['morning_shortfall'],
                    'objective':key(candidate)[2]})
            if key(candidate)<key(winner):winner=candidate
            if count>=allowance:break
        if winner is not previous_best:
            winner['planning']['strategy']=name
            log.append({'kind':name,'from_cost':previous_best['model_cost'],'to_cost':winner['model_cost'],
                'from_violation':previous_best['constraint_violation_score'],'to_violation':winner['constraint_violation_score'],
                'from_objective':key(previous_best)[2],'to_objective':key(winner)[2]})
            best=winner;accepted+=1
        if stopped:break
    best['planning']['timing_comparison']={'evaluated':attempts,'expanded':expanded,'accepted':accepted,'budget_limited':stopped,
        'before_cost':seed['model_cost'],'after_cost':best['model_cost'],
        'before_violation':seed['constraint_violation_score'],'after_violation':best['constraint_violation_score'],
        'before_objective':key(seed)[2],'after_objective':key(best)[2],
        'global_optimum_proven':False,'improvements':log,
        'cheaper_rejected':sorted(rejected,key=lambda r:r['cost'])[:6]}
    return best
