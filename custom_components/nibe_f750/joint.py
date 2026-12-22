"""Joint receding-horizon search over commands the integration can actually send.

All heat/power remain model estimates. Native firmware owns the actuators.
Commands respect write timing; price/weather intervals remain quarter-hourly.
"""
from dataclasses import asdict, dataclass, replace
from bisect import bisect_right
from datetime import datetime
from zoneinfo import ZoneInfo
import math
from typing import NamedTuple
from time import monotonic
from .engine import (ROOM1, ROOM2, C1, C2, SUPPLY, REQUIRED, DHW, fresh, number,
                     capacity_balance, demand_temperature, offset_levels)
from .offset import inputs
from .native import (response_step, emitter_estimate, attainable_supply, primary_degree_minutes_step,
                     modulating_supply)
from .adaptive import filtered_heat, sharing_response, shunt_evidence
from .predictive import DEFAULTS, MARKET_HORIZON_SECONDS, background_gain, thermal_step
from .dhw import policy, charge, next_deadline
from .defrost import overlap
from .timing import improve as improve_timing
from .work import ReservedBudget, has_time, seconds_left
from .coordination import (COMMAND_SECONDS, COMMIT_SECONDS, COMPRESSOR_ONLY_DM_FLOOR,
                           committed_offset, compressor_only_supply_target, differential_rate,
                           sustaining_supply_target)
from .temporary_heat import EVENT_SECONDS, NO_HEAT, cooler_room_needs_heat, forecast_warmth, limit_offset_drop
from .economics import Recovery, plan_limits, publish_recovery, recovery_limits, room_heat_shortfall, selection_key
from .economics import electricity_kwh, recovery_kwh
from .space_heat import compressor_kw, space_heating_estimate
from .dispatch import HeatSchedule, dispatch, modulation_trials, transfers as dispatch_transfers
from .native_curve import HeatingCurve, planning_curve
from .native_supply import SupplyResponse
from .plan_costs import day_bounds
from .market import Market, simulation_slots


class Activity(NamedTuple):
    """One continuous activity within a command, tariff and fan setting."""
    start: float
    end: float
    action: str
    inline_kw: float
    space_heat_kwh: float
    compressor_kwh: float

@dataclass(frozen=True, slots=True)
class DeferHeat:
    until: float
    bridge: bool=False


def cheaper_windows(slots, now, market=None):
    """Find explicit later buying opportunities across all known intervals.

    Average prices over real durations (including partial quarters). Retain
    both an early meaningful price drop and the cheapest two-hour window;
    physics and comfort are checked by the complete command simulation.
    """
    if not slots:return []
    windows = (market or Market(slots)).buying_windows(now + COMMAND_SECONDS)
    # A tiny price change is not a reason by itself to create a defer family.
    drop=max(.05,abs(slots[0]['price'])*.05)
    useful=[r for r in windows if r[1]<slots[0]['price']-drop]
    if not useful:return []
    first=useful[0];best=min(useful,key=lambda r:r[1])
    selected=[first]
    if best[0]-first[0]>=3600:selected.append(best)
    return [time for time,_ in selected]


@dataclass(slots=True)
class State:
    room: float
    water: float
    supply: float
    heat: float
    stored: float
    dm: float
    running: bool
    charging: bool
    pending: bool
    offset: float
    mode: str
    cost: float=0.
    penalty: float=0.
    aux: float=0.
    shortfall: float=0.
    parent: object=None
    command: object=None
    pieces: object=None
    completed_day: str=''
    violation: float=0.
    room_delta: float=0.
    comfort_risk: float=0.
    offset_direction: float=0.
    offset_changed: float=0.
    temporary_warmth: tuple=(0., 0.)
    worst_deficit: float=0.
    end_deficit: float=0.
    last_deficit_hours: float=0.
    coldest_room_c: float=math.inf
    cold_deficit_degree_hours: float=0.
    delivered_kwh: float=0.
    dispatch_error: float=0.
    frost_cycle: bool=False


def plan(slots, states, now, model=None, response=None, min_hz=20., max_hz=84.,
         command_not_before=None, budget=None, emitter=None, width=18, incumbent=None, optimise_dispatch=False):
    """Compare complete price-aware rollouts with the bounded beam search.

    Rollouts retain deliberate coasting paths that a prefix-ranked beam can
    discard before delayed heat/cost effects become visible. Every candidate
    uses the same native simulation, reserve policy and objective.
    """
    started=monotonic()
    if slots and not (model or {}).get('_market'):
        model = {**(model or {}), '_market': Market(slots, max_hz)}
    full_budget = budget
    dispatch_available = optimise_dispatch and (not budget or has_time(budget, 5.))
    if dispatch_available and budget:
        budget = ReservedBudget(budget, min(10., seconds_left(budget)*.55))
    results=[]
    keep=bool(incumbent and 0<=now-incumbent.get('generated_at',0)<=1200 and incumbent.get('commands'))
    windows=cheaper_windows(slots, now, (model or {}).get('_market'))
    has_sustained_capacity = any('sustained_heat_kw' in s for s in slots)
    def replay(commands):
        return _search(slots,states,now,model,response,min_hz,max_hz,
            command_not_before,budget,emitter,width=1,strategy='previous',incumbent={'commands':commands})

    reference = None
    if has_sustained_capacity:
        reference = _search(slots,states,now,model,response,min_hz,max_hz,
            command_not_before,budget,emitter,width=1,strategy='capacity')
        results.append(reference)
        commands = reference['commands']
        first = next((i for i, command in enumerate(commands) if not command['locked']), None)
        if first is not None and (budget is None or has_time(budget, 3.)):
            lower = offset_levels(states[C1])[0]
            if commands[first]['offset'] > lower:
                reduced = commands[:first] + [{**commands[first], 'offset': lower}] + commands[first+1:]
                candidate = replay(reduced)
                if candidate['commands'][first]['offset'] < commands[first]['offset']:
                    candidate['planning']['strategy'] = 'coast in next write interval'
                    results.append(candidate)
    n_baselines = len(results)
    strategies = ['steady']
    strategies += (['previous'] if keep else [])+['flex']+[DeferHeat(t,bridge) for t in windows for bridge in (False,True)]+[-3., -10., 0.]
    for strategy in strategies:
        if budget:
            budget.check_cancelled()
            if results and not has_time(budget, 3.):break
        result=_search(slots,states,now,model,response,min_hz,max_hz,
            command_not_before,budget,emitter,width=4,strategy=strategy,incumbent=incumbent if keep else None)
        results.append(result)
    base_search_complete=len(results)==n_baselines+len(strategies)
    room_reference = reference['heat_balance'] if reference else None
    # Try removing near-term heating while retaining the entire later plan.
    # Unlike an all-day defer template, this tests a local timing correction.
    initial_limits = plan_limits(results, results[0]['model'])
    seed=min(results,key=lambda r: selection_key(r, initial_limits, room_reference))
    steady = next((r for r in results if r['planning']['strategy'] == 'price-aware steady'), None)
    if steady and seed is not steady:
        # A long cheap or mild stretch can support steady operation even when
        # the later horizon needs the capacity/recovery schedule.
        backups = [(seed, 3, 1.), (seed, 6, 1.), (reference, 6, .5)]
        levels = offset_levels(states[C1])
        tested = set()
        for backup, count, share in backups:
            if not backup or (budget and not has_time(budget, 3.)):
                break
            commands = []
            for command, gentle in zip(backup['commands'], steady['commands']):
                if not command['locked'] and command['start'] < now + count*COMMAND_SECONDS:
                    wanted = (1.-share)*command['offset'] + share*gentle['offset']
                    command = {**command, 'offset': min(levels, key=lambda offset: abs(offset-wanted))}
                commands.append(command)
            signature = tuple(c['offset'] for c in commands)
            if signature == tuple(c['offset'] for c in backup['commands']) or signature in tested:
                continue
            tested.add(signature)
            candidate = replay(commands)
            candidate['planning']['strategy'] = 'Early part-load heating'
            results.append(candidate)
        initial_limits = plan_limits(results, results[0]['model'])
        seed = min(results, key=lambda r: selection_key(r, initial_limits, room_reference))
    lower=offset_levels(states[C1])[0]
    deadlines=sorted(set([now+1800,now+3600,now+7200]+windows[:1]))
    for until in deadlines:
        if budget:
            budget.check_cancelled()
            if not has_time(budget, 4.):break
        commands=[{**c,'offset':lower} if not c.get('locked') and c['start']<until else dict(c) for c in seed['commands']]
        if commands==seed['commands']:continue
        candidate=_search(slots,states,now,model,response,min_hz,max_hz,
            command_not_before,budget,emitter,width=4,strategy='previous',
            incumbent={'commands':commands})
        candidate['planning']['strategy']='coast-patch until '+str(int(until))
        candidate['planning']['defer_until']=until
        results.append(candidate)
    if budget is None or has_time(budget, 6.):
        results.append(_search(slots,states,now,model,response,min_hz,max_hz,
            command_not_before,ReservedBudget(budget,3.) if budget else None,emitter,width=width))
    base_search_complete=base_search_complete and (budget is None or any(r['planning']['strategy']=='beam' for r in results))
    previous_deadline = incumbent.get('planning', {}).get('recovery_deadline') if keep else None
    limits = plan_limits(results, results[0]['model'], now=now, deadline=previous_deadline)
    def rank(result):
        return selection_key(result, limits, room_reference)
    best=min(results,key=rank)
    seed=best
    expanded=sum(r['planning']['expanded'] for r in results)
    alternatives=[r for r in results if r['planning']['strategy'] in ('price-aware previous','price-aware flex','price-aware steady')]
    best=improve_timing(seed,slots,offset_levels(states[C1]),replay,rank,budget,alternatives=alternatives)
    if best is not seed:results.append(best)
    if dispatch_available:
        budget = full_budget
        timing = best['planning']['timing_comparison']
        best, dispatch_diagnostics = improve_dispatch(best, results, slots, states, now, model, response,
            min_hz, max_hz, command_not_before, budget, emitter, rank, replay)
        best['planning']['timing_comparison'] = timing
        best['planning']['dispatch'] = dispatch_diagnostics
    best['planning']['search_seconds']=round(monotonic()-started,3)
    best['planning']['total_expanded']=expanded+best['planning']['timing_comparison']['expanded'] \
        + best['planning'].get('dispatch', {}).get('native_expanded', 0)
    best['planning']['price_lookahead_hours']=(slots[-1]['end']-now)/3600
    best['planning']['defer_until_candidates']=windows
    best['planning']['candidate_schedules']=len(results)
    best['planning']['selected_strategy']=best['planning']['strategy']
    if best['planning']['strategy'] == 'price-aware steady':
        for command in best['commands']:
            if command['action'] == 'heat' and command['reason'] == 'Price and stored-heat optimisation':
                command['reason'] = 'Steady space-heating schedule'
    publish_recovery(best, limits, now)
    best['planning']['candidate_costs']=[{'strategy':r['planning']['strategy'],
        'first_move':next(({k:c[k] for k in ('start','offset','dhw_mode','action')}
                           for c in r['commands'] if not c['locked']),None),
        'selection_key':rank(r),
        'cost':r['model_cost'],'violation':r['constraint_violation_score'],'recovery':r['recovery'],
        'space_heat':r['planning']['space_heat'],
        'objective':r['selection_score'][1],'ranked_objective':rank(r)[2],'morning_shortfall':r['morning_shortfall'],'comfort_risk':r['comfort_risk'],**r['objective_components'],'defer_until':r['planning'].get('defer_until')} for r in results]
    best['planning']['search_limited']=any(r['planning']['search_limited'] for r in results) or not base_search_complete or best['planning']['timing_comparison']['budget_limited']
    if reference:
        def comparison(result):
            command = next((c for c in result['commands'] if not c['locked']), {})
            return {**result['heat_balance'], 'cost': result['model_cost'],
                    'extra_room_shortfall_c': room_heat_shortfall(result['heat_balance'], room_reference),
                    'first_command': {k: command[k] for k in ('start', 'offset', 'action') if k in command}}

        coasts = [r for r in results if r['planning']['strategy'] == 'coast in next write interval'
                  or next((c['action'] for c in r['commands'] if not c['locked']), None) == 'off']
        best['planning']['heat_balance'] = {
            'start': now, 'end': best['horizon_end'], 'capacity_reference': comparison(reference),
            'selected': comparison(best), 'coast': comparison(min(coasts, key=rank)) if coasts else None,
        }
        if max(best['heat_balance']['end_room_c'], room_reference['end_room_c']) < best['model']['room_min_c']:
            best['message'] = 'Forecast heating capacity falls short of the room minimum'
    return best


def improve_dispatch(incumbent, results, slots, states, now, model, response, min_hz, max_hz,
                     command_not_before, budget, emitter, rank, replay):
    """Keep a native-replayed incumbent while the solver improves heat timing."""
    started = monotonic()
    diagnostics = {'initial_cost_sek': incumbent['model_cost'], 'solves': [], 'native_replays': 0, 'native_expanded': 0,
                   'modulation_replays': 0, 'invalid_replays': 0, 'selected': False,
                   'bound_scope': 'Reduced dispatch model only'}
    winner = incumbent
    tracking_plan = None
    schedule = None

    def available():
        if budget:
            budget.check_cancelled()
            return seconds_left(budget)
        return max(0., 10. - (monotonic()-started))

    def compatible(candidate):
        baseline = incumbent['steps'][-1]
        end = candidate['steps'][-1]
        return (all(end[key] >= baseline[key]-.05 for key in ('room1','room2'))
                and end['water'] >= baseline['water']-.5)

    def consider(candidate, label):
        nonlocal winner
        diagnostics['native_replays'] += 1
        diagnostics['native_expanded'] += candidate['planning']['expanded']
        if compatible(candidate) and rank(candidate) < rank(winner):
            candidate['planning']['strategy'] = label
            winner = candidate

    def try_replay(evaluate, *args, **kwargs):
        try:
            return evaluate(*args, **kwargs)
        except ValueError as err:
            diagnostics['invalid_replays'] += 1
            diagnostics.setdefault('first_replay_error', str(err))
            return None

    levels = offset_levels(states[C1])
    # Test local part-load alternatives independently of the solver. Keep
    # time for its first projection and the final colder-weather comparison.
    for commands in modulation_trials(incumbent, levels):
        if available() < 2.5:
            break
        candidate = try_replay(replay, commands)
        if candidate is not None:
            diagnostics['modulation_replays'] += 1
            consider(candidate, 'Local part-load heating')

    for iteration in range(2):
        remaining = available()
        if remaining < 1.6:
            break
        anchor = tracking_plan or incumbent
        try:
            trace = getattr(budget, 'trace', None)
            def solve():
                return dispatch(anchor, model or {}, min_hz, max_hz, min(2.5, remaining*.32),
                                requirements=incumbent)
            schedule, info = trace.solve(solve) if trace else solve()
        except (ImportError, ValueError, RuntimeError) as err:
            diagnostics['solves'].append({'status': str(err)})
            break
        diagnostics['solves'].append(info)
        if schedule is None:
            break
        scale = 1.
        for attempt in range(3):
            if available() < .9:
                break
            projected = try_replay(_search,slots,states,now,model,response,min_hz,max_hz,
                command_not_before,budget,emitter,width=4,strategy=replace(schedule,scale=scale))
            if projected is None:
                break
            if scale == 1.:
                tracking_plan = projected
            consider(projected, 'Full-horizon dispatch')
            actual_heat = projected['planning']['space_heat']['space_heat_kwh']
            if attempt == 0:
                target_heat = sum(q*(cmd['end']-cmd['start'])/3600.
                                  for (_,q,_,_),cmd in zip(schedule.heat_kw,anchor['commands']))
                scale = min(1.25,max(.65,target_heat/max(.01,actual_heat)))
                if abs(scale-1.)<.04:
                    scale = .94
            else:
                scale = (1.+scale)/2.
        # A dispatch is re-anchored to the estimated heat actually delivered
        # by its native controls. Once a second model is fitted, spend the
        # remaining time on smaller, jointly shifted commands.
        if not iteration and available() < 5.:
            break

    seen = set()
    for pass_number in range(2):
        anchor = incumbent if pass_number == 0 else winner
        if pass_number and anchor is incumbent:
            break
        for commands in dispatch_transfers(anchor, levels, schedule):
            if available() < .65:
                break
            signature = tuple(c['offset'] for c in commands)
            if signature not in seen:
                seen.add(signature)
                candidate = try_replay(replay, commands)
                if candidate is not None:
                    consider(candidate, 'Dispatch timing refinement')

    if winner is not incumbent and available() < .35:
        diagnostics['sensitivity'] = {'accepted': False, 'reason': 'Decision deadline'}
        winner = incumbent
    if winner is not incumbent:
        # Compare the same native commands when outdoor temperatures are
        # modestly lower and sustained output is overestimated.
        colder = [{**slot,'outdoor':slot['outdoor']-.5} for slot in slots]
        stressed_model = {**(model or {}), '_space_heat_derate': .95}
        def stress(plan):
            return _search(colder,states,now,stressed_model,response,min_hz,max_hz,
                command_not_before,budget,emitter,width=1,strategy='previous',incumbent=plan)
        before, after = try_replay(stress, incumbent), try_replay(stress, winner)
        if before is None or after is None:
            diagnostics['sensitivity'] = {'accepted': False, 'reason': 'No valid sensitivity replay'}
            winner = incumbent
    if winner is not incumbent:
        low_before = before['heat_balance']['coldest_room_c']
        low_after = after['heat_balance']['coldest_room_c']
        diagnostics['sensitivity'] = {'reference_minimum_c': low_before,'candidate_minimum_c': low_after,
                                      'outdoor_change_c': -.5,'space_heat_factor': .95}
        old_deficit = max(0., before['model']['room_min_c'] - low_before)
        new_deficit = max(0., after['model']['room_min_c'] - low_after)
        if (new_deficit > old_deficit + .08
                or after['morning_shortfall'] > before['morning_shortfall'] + .10):
            diagnostics['sensitivity']['accepted'] = False
            winner = incumbent
        else:
            diagnostics['sensitivity']['accepted'] = True
    if winner is not incumbent:
        diagnostics['selected'] = True
        results.append(winner)
    diagnostics['selected_cost_sek'] = winner['model_cost']
    diagnostics['runtime_seconds'] = round(monotonic()-started, 3)
    return winner, diagnostics


def native_curve_plan(slots, states, now, model, response, min_hz, max_hz, curve, budget, emitter,
                      *, supply_response=None):
    """Replay the native degree-minute controller with a fixed heating curve."""
    response = dict(response or {})
    response.setdefault('curve', asdict(curve))
    if supply_response is not None:
        response.setdefault('supply_response', asdict(supply_response))
    return _search(slots, states, now, model, response, min_hz, max_hz, now,
                   budget, emitter, width=1, strategy=curve)


def _search(slots, states, now, model=None, response=None, min_hz=20., max_hz=84.,
         command_not_before=None, budget=None, emitter=None, width=18, strategy=None, incumbent=None,
         assess_inline_comfort=False):
    m={**DEFAULTS,**(model or {})};response=response or {}
    m.setdefault('room2_target_c', m['room_target_c'])
    native_reference = isinstance(strategy, HeatingCurve)
    tables = m.pop('_space_heat_tables', {})
    measured_flow = m.pop('_space_heat_flow', None)
    space_heat_derate = m.pop('_space_heat_derate', 1.)
    heat_schedule = {t: (q*strategy.scale, water, mode) for t,q,water,mode in strategy.heat_kw} if isinstance(strategy,HeatSchedule) else {}
    def numeric(key, low, high):
        try:value=float(m[key])
        except (KeyError,TypeError,ValueError):raise ValueError('Invalid model parameter: '+key)
        if not math.isfinite(value) or not low<=value<=high:raise ValueError('Invalid model parameter: '+key)
        m[key]=value
    for key,lo,hi in (('heat_loss_kw_per_k',.001,15),('thermal_capacity_kwh_per_k',1,200),
                      ('compressor_heat_kw',.1,20),('dhw_heat_kw',.1,20),('tank_capacity_kwh_per_k',.01,5),
                      ('compressor_max_supply_diff_c',1,25),
                      ('room_min_c',5,35),('room_target_c',5,35),('room2_target_c',5,35),
                      ('room_max_c',5,35),('inline_room_min_c',16,23),
                      ('tank_min_c',10,80),('tank_target_c',10,80),('tank_max_c',20,80)):
        numeric(key,lo,hi)
    for key,default,lo,hi in (('internal_gain_kw',0,-10,20),('heating_lag_hours',1,0,12),
                            ('initial_heat_kw',0,0,30),('auxiliary_limit_kw',0,0,10),
                            ('dhw_fraction',.75,.05,1),('dhw_start_c',m['tank_target_c'],10,80),
                            ('dhw_supply_c',55,10,100),('response_uncertainty_c',.2,0,5),
                            ('room_recovery_margin_c',0.,0,.25)):
        m.setdefault(key,default);numeric(key,lo,hi)
    frost = m.get('defrost')
    sample=inputs(states,now,m['compressor_heat_kw'], planning=bool(frost and frost['active']))
    if sample is None:
        raise ValueError('Fresh degree minutes, supply and compressor readings are required for joint planning')
    if not slots or slots[0]['start']>now+1 or slots[-1]['end']<=now:
        raise ValueError('No continuous known-price and weather interval is available')
    if not 0<min_hz<=max_hz<=150:
        raise ValueError('Invalid compressor frequency limits')
    def read(e):
        s=states.get(e)
        v=number(s.state) if fresh(s,now) else None
        if v is None:raise ValueError('Fresh room, tank and comfort-mode readings are required')
        return v
    rooms=[read(ROOM1),read(ROOM2)]
    initial_room=sum(rooms)/2
    temporary = m.get('temporary_heat', NO_HEAT)
    history = m.pop('_warmth_history', ())
    warmth_times = [now, *(t for t, _ in history)]
    profiles = [temporary, *(profile for _, profile in history)]
    def warmth_at(at):
        i = bisect_right(warmth_times, at) - 1
        return forecast_warmth(profiles[i], (at - warmth_times[i]) / 3600.)
    initial_warmth = tuple(excess for excess, _ in temporary)
    has_temporary_heat = any(initial_warmth)
    baseline_rooms = tuple(value - warmth for value, warmth in zip(rooms, initial_warmth))
    room = sum(baseline_rooms) / 2
    water=(read('sensor.vp_hot_water_top_bt7')+read('sensor.vp_hot_water_charging_bt6'))/2
    native_mode=states.get(DHW)
    if not fresh(native_mode,now) or native_mode.state not in ('Normal','Economy','Lux'):
        raise ValueError('Native DHW comfort mode is unavailable')
    if not all(5<=r<=35 for r in rooms) or not 10<=water<=80:
        raise ValueError('Room or tank reading is outside the physical model range')
    if not all(m['room_min_c'] <= m[key] <= m['room_max_c'] for key in ('room_target_c', 'room2_target_c')):
        raise ValueError('Configured comfort bounds are inconsistent')
    setpoint_difference = m['room2_target_c'] - m['room_target_c']
    mean_room_target = (m['room_target_c'] + m['room2_target_c']) / 2.
    requested_tank_target=m['tank_target_c']
    native_goal_limited=requested_tank_target>m['tank_max_c'] or m['tank_min_c']>m['tank_max_c']
    m['tank_target_c']=min(requested_tank_target,m['tank_max_c'])
    levels=offset_levels(states[C1])
    if not levels:raise ValueError('Native offset limits are unavailable')
    previous_end=now
    if slots[-1]['end']>now+MARKET_HORIZON_SECONDS+1:raise ValueError('Planning horizon exceeds two market days')
    for s in slots:
        if not all(isinstance(s.get(k),(int,float)) and math.isfinite(s[k]) for k in ('start','end','price','outdoor')) or abs(s['start']-previous_end)>1e-3 or s['end']<=s['start']:
            raise ValueError('Invalid or discontinuous planning timeline')
        previous_end=s['end']
    reference_hz=m.get('frequency_reference_hz',max_hz)
    if not isinstance(reference_hz,(int,float)) or not math.isfinite(reference_hz) or not max_hz<=reference_hz<=150:raise ValueError('Invalid frequency reference')
    cap=m['compressor_heat_kw']*max_hz/reference_hz
    building = m.get('building_heat_loss', {})
    validated = building.get('validated', False)
    if 'heat_loss_kw_per_k' in building:
        for key in ('heat_loss_kw_per_k', 'thermal_capacity_kwh_per_k', 'internal_gain_kw'):
            m[key] = building[key]
        m['heating_lag_hours'] = building.get('heating_lag_hours', m['heating_lag_hours'])
    # Keep the native speed and supply simulation on its learned scale.
    # Apply observed sustained capacity to the heat reaching the rooms.
    def native_capacity(chunk):
        return cap * chunk.get('ventilation_max_hz', max_hz) / max_hz

    def heat_ratio(chunk):
        sustained = chunk.get('sustained_heat_kw')
        if sustained is None:
            sustained = building.get('sustained_heat_kw')
        return 1. if sustained is None else sustained / native_capacity(chunk)

    def efficiency_table(chunk):
        return tables.get(chunk.get('ventilation_airflow_m3h', measured_flow))

    def net_load(chunk, room):
        delta = chunk.get('ventilation_loss_delta', 0.)
        return (max(.001, m['heat_loss_kw_per_k'] + delta) * (room - chunk['outdoor'])
                + delta * chunk.get('ventilation_inlet_offset', 0.)
                - background_gain(m, chunk['local_hour']))

    stored_heat = (m['initial_heat_kw'] if m.get('active_compressor_heat_kw') is not None
                   else m['initial_heat_kw'] * heat_ratio(slots[0]))
    if building.get('stored_heat_kw') is not None:
        stored_heat = building['stored_heat_kw']
    m['dhw_fraction']=min(m['dhw_fraction'],max_hz/reference_hz)
    aux_limit=max(0,m.get('auxiliary_limit_kw',0.))
    market = m.pop('_market', None) or Market(slots, max_hz)
    slots = simulation_slots(slots, inline_enabled=aux_limit > 0.)
    calibration=response.get('plant_emitter') or emitter_estimate({**sample, 'mode':None if has_temporary_heat else sample['mode'],
                                  'time':sample.get('measurement_time',sample['time'])},initial_room,m,emitter)
    conductance=calibration['conductance_kw_per_k']
    supply_response = SupplyResponse(**response.get('supply_response', {}))
    heating_hours = supply_response.heating_hours or .5
    cooling_hours = supply_response.cooling_hours or .5
    if supply_response.heating_hours and supply_response.degrees_per_hz:
        # Express the fitted BT61 rise per Hz on the same nominal heat scale
        # used by the command search and by the dispatch projection.
        conductance = m['compressor_heat_kw'] / (reference_hz * supply_response.degrees_per_hz)
        calibration = {**calibration, 'conductance_kw_per_k': conductance, 'source': 'Fitted BT61 response'}
    theta=response.get('theta',[.35,.25,.75,0.])
    dm_ceiling = response.get('dm_ceiling') or 1000.
    max_supply_diff = m['compressor_max_supply_diff_c']
    gain=response.get('offset_gain',2.5)
    if not isinstance(gain,(int,float)) or not math.isfinite(gain) or not 0<gain<=10:raise ValueError('Invalid native offset gain')
    curve = planning_curve(response, sample)
    gain = curve.offset_gain
    response = {**response, 'curve': asdict(curve), 'offset_gain': gain, 'supply_response': asdict(supply_response)}
    balance_uncertainty = building.get('recent_balance_error_c') or 0.
    uncertainty=min(.25,max(.05,m['response_uncertainty_c']*.5,balance_uncertainty*.5),max(0,(m['room_max_c']-m['room_min_c'])/4))
    # Score the optional inline replay at its own floor while modelling the
    # compressor controls with their usual room bounds.
    margin = (0. if assess_inline_comfort or native_reference else
              min(m['room_recovery_margin_c'], (m['room_max_c'] - m['room_min_c']) / 4))
    recovery_room_min = m['inline_room_min_c'] if assess_inline_comfort else m['room_min_c'] + margin
    comfort_floor = recovery_room_min if assess_inline_comfort else m['room_min_c'] + max(uncertainty, margin)
    room_response=m.get('room_response',{})
    shunt = shunt_evidence(states, now)
    rates=[room_response.get(k,0.) for k in ('coasting_rate','heating_rate')]
    if any(not isinstance(v,(int,float)) or not math.isfinite(v) or abs(v)>.3 for v in rates):raise ValueError('Invalid differential room response')
    def room_pair(r, delta, warmth):
        return (r + baseline_rooms[0] - room + delta + warmth[0],
                r + baseline_rooms[1] - room - delta + warmth[1])
    def cold_room(n, preference_difference=0.):
        primary, secondary = room_pair(n.room, n.room_delta, n.temporary_warmth)
        return demand_temperature(primary, secondary, preference_difference, m['room_min_c'])
    profile=m.get('dhw_profile',[m['dhw_draw_kw']]*24)
    if len(profile)!=24 or any(not math.isfinite(v) or v<0 for v in profile):raise ValueError('Invalid hourly DHW profile')
    zone=ZoneInfo(m.get('timezone','Europe/Stockholm'))
    _, midnight = day_bounds(now, zone)
    end=slots[-1]['end']
    earliest=max(now,command_not_before or now)
    # A future gate is observed on the next minute tick; plan conservatively.
    if earliest>now+1:earliest=min(end,now+math.ceil((earliest-now)/60.)*60.)
    balance = None if native_reference else capacity_balance(
        states, now, m['room_min_c'], m['room_max_c'], response, m['compressor_heat_kw'])
    first=State(room,water,sample['supply'],sample['heat'],stored_heat,
                sample['dm'],sample['compressor_on'],sample['mode']=='Hot water' and sample['compressor_on'],
                m.get('dhw_morning_pending',False),sample['offset'],native_mode.state,
                temporary_warmth=initial_warmth, frost_cycle=bool(frost and frost['weight']))
    if m.get('dhw_morning_completed'):
        first.completed_day=datetime.fromtimestamp(now,zone).date().isoformat()
    first.offset_direction=m.get('c1_direction',0.);first.offset_changed=m.get('c1_changed',0.)
    beam=[first];cursor=now;slot_index=0;expanded=0;limited=False
    # Endpoint energy has an economic value, not a fixed 20°C equality/penalty.
    # Value the same deficit identically even if a candidate changes the
    # fan preset during the last minutes before the forecast ends.
    tail_price = market.terminal_price
    last_slot = {**market.recovery, 'local_hour': datetime.fromtimestamp(end - .001, zone).hour}
    reference_heat = native_capacity(last_slot)*heat_ratio(last_slot)
    reference_speed = last_slot.get('ventilation_max_hz', max_hz)
    # Charge scales both water output and compressor Hz by the same fraction.
    # Use the tank supply temperature here, not the space-heating operating point.
    recovery_water_cop = max(1., last_slot.get('ventilation_dhw_heat_kw', m['dhw_heat_kw'])
                             / compressor_kw(reference_hz, m['dhw_supply_c']))
    water_heat_price = tail_price / recovery_water_cop
    reference_heat, reference_power, _ = space_heating_estimate(
        reference_speed, 38., reference_heat, last_slot, efficiency_table(last_slot))
    recovery_space_cop = max(1.5, reference_heat / max(.1, reference_power))
    heat_price = tail_price / recovery_space_cop
    def heat_in_transit(n):
        load=max(0,net_load(last_slot,n.room))
        return max(0,n.stored-load)*m.get('heating_lag_hours',0.)
    def terminal(n):
        deficit=max(0,(recovery_room_min-cold_room(n))*m['thermal_capacity_kwh_per_k']-heat_in_transit(n))
        water_deficit=max(0,m['tank_min_c']-n.water)*m['tank_capacity_kwh_per_k']
        return tail_price * recovery_kwh(deficit, water_deficit, recovery_space_cop, recovery_water_cop)
    def metrics(n, hours, morning):
        return Recovery.measured(n.violation, hours, n.worst_deficit, n.end_deficit, n.last_deficit_hours, morning)
    def state_rank(n, recovery, limits):
        return (*recovery.misses(limits), n.dispatch_error, n.cost+terminal(n), n.comfort_risk, n.aux, n.penalty)
    while cursor<end-1e-6:
        if budget:
            if not native_reference and hasattr(budget,'remaining') and not has_time(budget, 3.):limited=True
            budget.check_cancelled() if limited else budget.check()
        holding=cursor<earliest-1e-6
        distribution = sharing_response(room_response, shunt, (cursor - now) / 3600.)
        stop=min(end,earliest if holding else cursor+COMMAND_SECONDS)
        while slot_index<len(slots)-1 and slots[slot_index]['end']<=cursor+1e-6:slot_index+=1
        chunks=[];j=slot_index;t=cursor
        while t<stop-1e-6:
            s=slots[j];until=min(stop,s['end'])
            if until<=t:raise ValueError('Invalid or discontinuous planning timeline')
            chunks.append({**s,'start':t,'end':until,'dt':(until-t)/3600.,
                           'locked':holding,'local_hour':datetime.fromtimestamp(t,zone).hour})
            t=until
            if t<stop-1e-6:j+=1
        simulated_chunks = []
        for chunk in chunks:
            dt = (chunk['end'] - chunk['start']) / 3600
            # Use the same bounded step for every policy on the Pi.
            n = max(1, math.ceil(dt * 12))
            h = dt / n
            warmth = [warmth_at(chunk['start'] + (k + 1) * h * 3600)
                      for k in range(n)] if has_temporary_heat or history else [(0., 0.)] * n
            hz_limit = chunk.get('ventilation_max_hz', max_hz)
            dhw_model = ({**m, 'dhw_fraction': min(m['dhw_fraction'], hz_limit / reference_hz),
                          'dhw_heat_kw': chunk.get('ventilation_dhw_heat_kw', m['dhw_heat_kw'])}
                         if 'ventilation_max_hz' in chunk else m)
            thaw = None
            if first.frost_cycle and chunk['start'] < frost['end'] + 1800:
                thaw = [overlap(frost, chunk['start'] + i*h*3600, chunk['start'] + (i+1)*h*3600)
                        for i in range(n)]
            simulated_chunks.append((chunk, dt, h, warmth, heat_ratio(chunk), hz_limit,
                                     native_capacity(chunk), dhw_model, efficiency_table(chunk), thaw))
        first_ratio = simulated_chunks[0][4]
        first_hz = simulated_chunks[0][5]
        first_cap = simulated_chunks[0][6]
        first_dhw = simulated_chunks[0][7]
        first_efficiency = simulated_chunks[0][8]
        base = curve.base(chunks[0]['outdoor'])
        dispatch_target = heat_schedule.get(cursor)
        candidates=[]
        due=next_deadline(stop-1e-4,str(zone))
        hours_to_due=max(0.,(due-stop)/3600)
        mean_draw=sum(profile[datetime.fromtimestamp(stop+(i+.5)*900,zone).hour] for i in range(max(1,math.ceil(hours_to_due*4))))/max(1,math.ceil(hours_to_due*4))
        def deadline_risk(n):
            if due>end+1e-5:return 0.
            full=m['tank_max_c']-.5
            if hours_to_due<=1e-6:return max(0,full-n.water)
            cooling=mean_draw+.0015*max(0,n.water-20)
            threshold=min(m['tank_max_c']-.5,m.get('dhw_start_c',m['tank_target_c']))
            wait=0. if n.charging and n.water<m['tank_max_c']-.1 else max(0,n.water-threshold)*m['tank_capacity_kwh_per_k']/max(.01,cooling)
            cooled=n.water-cooling*min(wait,hours_to_due)/m['tank_capacity_kwh_per_k']
            achievable=min(m['tank_max_c'],cooled+max(0,first_dhw['dhw_heat_kw']*first_dhw['dhw_fraction']-cooling)*max(0,hours_to_due-wait)/m['tank_capacity_kwh_per_k'])
            return max(0,full-achievable)
        for previous in beam[:1] if limited else beam:
            if budget:
                if not native_reference and hasattr(budget,'remaining') and not has_time(budget, 3.):limited=True
                budget.check_cancelled() if limited else budget.check()
            if native_reference:
                reserve = {'dhw': 'Normal', 'dhw_reason': 'Native Normal hot water', 'dhw_morning_override': False}
            else:
                reserve=policy(previous.water,previous.charging,False,cursor,
                               {**first_dhw,'dhw_morning_pending':previous.pending,'dhw_morning_completed':previous.completed_day==datetime.fromtimestamp(cursor,zone).date().isoformat()},allow_pause=True)
            modes=[previous.mode] if holding else ['Economy','Normal']
            # Forced reserve/charge completion collapses equivalent choices.
            if not holding and reserve['dhw']=='Normal':modes=['Normal']
            offsets=[previous.offset] if holding else levels
            indoor_mean = previous.room + sum(previous.temporary_warmth) / 2
            if limited and not holding:
                cheap=chunks[0]['price']<=market.bands(cursor)[1]
                preferred=m['room_target_c'] if cheap else m['room_min_c']+uncertainty+.3
                relative_room = cold_room(previous, setpoint_difference if cheap else 0.)
                load=net_load(chunks[0],preferred)
                need=max(0.,min(first_cap,(load+(preferred-relative_room)*m['thermal_capacity_kwh_per_k']/2)/first_ratio))
                desired_supply=indoor_mean+need/conductance+1.5
                wanted=(desired_supply-base)/gain
                offsets=[min(levels,key=lambda v:abs(v-wanted))]
                if reserve['dhw']=='Normal':modes=['Normal']
                else:modes=['Normal' if cheap and previous.water<=m.get('dhw_start_c',m['tank_target_c']) else 'Economy']
            if strategy is not None and not native_reference and strategy not in ('capacity', 'steady') and not heat_schedule and not holding:
                # Compare the current price to known later prices, never a
                # hard-coded clock window. Restore heat ahead of a predicted
                # comfort shortfall, including heat already in transit.
                low, _, high = market.bands(cursor)
                value=max(0.,min(1.,(high-chunks[0]['price'])/max(.1,high-low)))
                floor=min(m['room_target_c'],m['room_min_c']+uncertainty+.15)
                target=floor+(m['room_target_c']-floor)*value
                cheap=value>=.5
                delay=max(.5,m.get('heating_lag_hours',1.))
                measured_cold = cold_room(previous)
                load=max(0.,net_load(chunks[0],measured_cold))
                stored_delta = (previous.stored-load)*delay/m['thermal_capacity_kwh_per_k']
                projected = measured_cold + stored_delta
                projected_for_target = cold_room(previous, value * setpoint_difference) + stored_delta
                need=max(0.,min(first_cap,(load+(target-projected_for_target)*m['thermal_capacity_kwh_per_k']/delay)/first_ratio))
                desired=indoor_mean+need/conductance
                wanted=(desired-base)/gain
                if not cheap and isinstance(strategy,(int,float)) and projected>m['room_min_c']+uncertainty:
                    wanted=strategy
                offsets=[min(levels,key=lambda v:abs(v-wanted))]
                if isinstance(strategy,DeferHeat):
                    # Before the cheaper window, either coast strictly or
                    # supply only a modelled comfort bridge. They are separate
                    # complete alternatives; neither bypasses actual limits.
                    past_defer = cursor >= strategy.until
                    target=m['room_target_c'] if past_defer else min(m['room_target_c'],m['room_min_c']+uncertainty+.1)
                    projected_for_target = cold_room(previous, setpoint_difference) + stored_delta if past_defer else projected
                    need=max(0.,min(first_cap,(load+(target-projected_for_target)*m['thermal_capacity_kwh_per_k']/delay)/first_ratio))
                    desired=indoor_mean+need/conductance
                    wanted=(desired-base)/gain
                    offsets=[min(levels,key=lambda v:abs(v-wanted))] if cursor>=strategy.until or strategy.bridge else [levels[0]]
                if strategy=='previous':
                    old=next((c for c in incumbent['commands'] if c['start']<=cursor<c['end']),None)
                    if old and number(old.get('offset')) is not None and old.get('dhw_mode') in ('Economy','Normal'):
                        offsets=[min(levels,key=lambda v:abs(v-float(old['offset']))) ]
                        modes=['Normal' if reserve['dhw']=='Normal' else old['dhw_mode']]
            # If all available compressor output is needed just to hold the
            # rooms, keep a low-temperature candidate from deliberately
            # throwing away the remaining heating demand.
            cold = cold_room(previous)
            warm = max(room_pair(previous.room, previous.room_delta, previous.temporary_warmth))
            available = first_cap * first_ratio
            if first_efficiency:
                available, _, _ = space_heating_estimate(
                    first_hz, previous.supply+1.5, available, chunks[0], first_efficiency)
            if (strategy == 'steady' or dispatch_target) and not holding:
                load = max(0., net_load(chunks[0], indoor_mean))
                target_room = min(m['room_target_c'], m['room_min_c'] + uncertainty + .45)
                delay = min(1., m['heating_lag_hours'])
                projected = cold + (previous.stored-load)*delay/m['thermal_capacity_kwh_per_k']
                need = max(0., load + (target_room-projected)*m['thermal_capacity_kwh_per_k']/8.)
                minimum = first_cap * first_ratio * min_hz / first_hz
                headroom = m['room_max_c'] - uncertainty - warm
                if headroom <= 0.:
                    need = min(need, max(0., load + headroom*m['thermal_capacity_kwh_per_k']/2.))
                elif load >= minimum:
                    need = max(minimum, need)
                if need < minimum:
                    need = 0.
                if dispatch_target:
                    wanted_heat, water_share, mode = dispatch_target
                    need = wanted_heat/max(.15,1.-water_share)
                    modes = ['Normal' if reserve['dhw']=='Normal' else mode]
                if need < .05:
                    offsets = [levels[0], previous.offset] if dispatch_target else [levels[0]]
                else:
                    nominal_min = first_cap * min_hz / first_hz
                    nominal = min(first_cap, max(nominal_min, need/first_ratio))
                    if first_efficiency:
                        bt12 = attainable_supply(indoor_mean, nominal, conductance) + 1.5
                        actual, _, _ = space_heating_estimate(
                            first_hz*nominal/first_cap, bt12, nominal*first_ratio, chunks[0], first_efficiency)
                        nominal = min(first_cap, max(nominal_min, nominal*need/max(.05, actual)))
                    continuing = previous.running and not previous.charging
                    equilibrium = attainable_supply(indoor_mean, nominal, conductance)
                    target_inputs = (previous.supply, equilibrium, previous.dm, nominal, theta,
                                     response.get('start_dm', -60.), continuing)
                    desired, lowest = modulating_supply(*target_inputs, (stop-cursor)/60., max_supply_diff, heating_hours)
                    _, after_reduction = modulating_supply(
                        *target_inputs, min(end-cursor, COMMIT_SECONDS)/60., max_supply_diff, heating_hours)
                    eligible = [v for v in levels if not continuing or curve.target(chunks[0]['outdoor'], v)
                                >= (max(lowest, after_reduction) if v < previous.offset else lowest)]
                    options = eligible or levels[-1:]
                    offsets = sorted(options, key=lambda v: abs(base+gain*v-desired))[:3 if dispatch_target and not limited else 1]
            load_at_minimum = max(0., net_load(chunks[0],m['room_min_c']))
            protect = (not native_reference and not holding and 'sustained_heat_kw' in chunks[0] and available <= load_at_minimum
                       and cold <= m['room_min_c'] + .6 and warm <= m['room_max_c'])
            drive_capacity = False
            if strategy == 'capacity' and not holding:
                # Find a full-horizon reference using the same actuator and DHW
                # model, driven by available heat and room headroom. It must
                # complete even if the optional price search runs out of time.
                delay = max(.5, m['heating_lag_hours'])
                load = net_load(chunks[0], indoor_mean)
                headroom = m['room_max_c'] - uncertainty - warm
                warming = max(0., previous.stored - load) * delay / m['thermal_capacity_kwh_per_k']
                room_heat = min(available, max(0., load + (headroom - warming) * m['thermal_capacity_kwh_per_k'] / delay))
                target = indoor_mean + room_heat / first_ratio / conductance
                drive_capacity = room_heat >= available - 1e-8 and warm <= m['room_max_c']
                if drive_capacity:
                    required_to_sustain = sustaining_supply_target(previous.supply, previous.dm, first_cap, theta)
                    target = max(target, required_to_sustain if required_to_sustain is not None else previous.supply + 3.)
                wanted = (target - base) / gain
                offset = min(levels, key=lambda v: abs(v - wanted))
                offsets = [offset]
                protect = protect or (drive_capacity and offset > previous.offset)
                # Mandatory hot-water protection already set the available modes.
                # Use the same bounded search over these modes as other rollouts.
            if protect:
                target = max(previous.supply, indoor_mean + first_cap / conductance)
                if aux_limit <= 0. or not chunks[0].get('inline_allowed', True):
                    target = max(target, compressor_only_supply_target(previous.supply, previous.dm))
                wanted = (target - base) / gain
                floor = next((v for v in levels if v >= wanted), levels[-1])
                offsets = list(dict.fromkeys(max(offset, floor) for offset in offsets))
            balancing = bool(balance and cursor == earliest and not holding)
            if native_reference:
                offsets = [strategy.offset]
                modes = ['Normal']
            elif balancing:
                # Only the first writable interval has measured shunt and
                # saturation evidence. Future cycles recheck it before writing.
                offsets = [balance['offset']]
            else:
                offsets=list(dict.fromkeys(committed_offset(o,previous.offset,previous.offset_direction,previous.offset_changed,cursor,
                    protect or cold<m['room_min_c'] or warm>m['room_max_c']) if not holding else o for o in offsets))
            if (not native_reference and not holding and has_temporary_heat and cursor - now < EVENT_SECONDS and previous.running
                    and not previous.charging and cooler_room_needs_heat(
                        room_pair(previous.room, previous.room_delta, previous.temporary_warmth),
                        temporary, m['room_min_c'])):
                target = curve.target(chunks[0]['outdoor'], previous.offset)
                offsets = list(dict.fromkeys(limit_offset_drop(offset, previous.offset, previous.supply, target,
                                                         gain, max_supply_diff, levels)
                                             for offset in offsets))
            for offset in offsets:
                for mode in modes:
                    expanded+=1
                    r,w,supply,heat,stored,dm=(getattr(previous,k) for k in ('room','water','supply','heat','stored','dm'))
                    running=previous.running;charging=previous.charging;completed_day=previous.completed_day
                    room_delta=previous.room_delta;comfort_risk=previous.comfort_risk
                    pending=reserve['dhw_morning_override'] if not holding else previous.pending
                    cost=previous.cost;penalty=previous.penalty;auxiliary_energy=previous.aux
                    miss=previous.shortfall;pieces=[];violation=previous.violation
                    worst = previous.worst_deficit
                    last_deficit = previous.last_deficit_hours
                    coldest_room = previous.coldest_room_c
                    cold_deficit = previous.cold_deficit_degree_hours
                    delivered_energy = previous.delivered_kwh
                    dispatch_error = previous.dispatch_error
                    supply_stop = None
                    frost_cycle = previous.frost_cycle
                    for chunk, dt, h, warmth, thermal_ratio, hz_limit, chunk_cap, dhw_model, efficiency, thaw in simulated_chunks:
                        energy=extra_energy=water_aux_energy=water_heat=0.;water_minutes=0.;activity=[]
                        blocked_minutes = clear_minutes = 0.
                        cycle = [0., 0.]
                        space_heat = space_electric = learned_minutes = heating_minutes = high_minutes = 0.
                        allowed_aux = aux_limit if chunk.get('inline_allowed', True) else 0.
                        fan_kw = chunk.get('ventilation_fan_kw', 0.)
                        vent_delta = chunk.get('ventilation_loss_delta', 0.)
                        inlet_offset = chunk.get('ventilation_inlet_offset', 0.)
                        required = curve.target(chunk['outdoor'], offset)
                        for k, extra_warmth in enumerate(warmth):
                            draw=profile[chunk['local_hour']]
                            observed_aux=min(allowed_aux,sample['inline']) if sample['mode']=='Hot water' else 0.
                            blocked, clear = thaw[k] if thaw and frost_cycle else (0., 0.)
                            qw,fraction,water_aux,charging=charge(w,mode!='Economy',charging,h,dhw_model,observed_aux,draw,
                                                                 blocked=blocked)
                            dhw=fraction>0 or (charging and blocked > 0.)
                            if dm>=0:running=False
                            elif dm<=response.get('start_dm',-60):running=True
                            if running and not dhw and supply - required > max_supply_diff:
                                # F750 menu 5.1.3 resets the backlog and stops heating.
                                if supply_stop is None:
                                    supply_stop = {'at': chunk['start'] + k*h*3600, 'target_c': required,
                                                   'supply_c': supply, 'before_dm': dm}
                                dm = 0.
                                running = False
                            # The fitted response describes operating heat. A stopped
                            # compressor accumulates degree minutes, not output.
                            heat=(response_step(heat,required-supply,dm,h,theta,chunk_cap+allowed_aux)
                                  if running or dhw else 0.)
                            compressor=0. if dhw or not running else max(chunk_cap*min_hz/hz_limit,min(chunk_cap,heat))
                            extra=0. if dhw or dm>response.get('aux_dm',-700) else min(allowed_aux,max(0,heat-chunk_cap))
                            if frost_cycle and (not thaw or (not running and not dhw and not frost['active']
                                    and chunk['start']+k*h*3600 <= frost['start'])):
                                # A candidate that ends the run cannot claim a later freshly thawed coil.
                                frost_cycle = False
                                blocked = clear = 0.
                            blocked_minutes += h*60*blocked
                            clear_minutes += h*60*clear
                            q=compressor*(1.-blocked)+extra
                            next_dm = primary_degree_minutes_step(dm, supply, required, h)
                            if allowed_aux <= 0.:
                                # A deficit observed below the compressor-only
                                # floor can recover without a simulated reset.
                                next_dm = max(min(dm, COMPRESSOR_ONLY_DM_FLOOR), next_dm)
                            dm = min(dm_ceiling, next_dm)
                            ambient = r + sum(extra_warmth) / 2
                            hz=reference_hz*fraction if dhw else hz_limit*compressor/chunk_cap
                            equilibrium = ambient + q / conductance
                            supply_lag = heating_hours if q > 0 else cooling_hours
                            supply=max(15.,min(80.,supply+(equilibrium-supply)*(1-math.exp(-h/supply_lag))))
                            bt12=m.get('dhw_supply_c',55.) if dhw else supply+1.5
                            power=compressor_kw(hz,bt12) if dhw else 0.
                            production=0.
                            if compressor > 0.:
                                production, power, support = space_heating_estimate(
                                    hz, bt12, compressor*thermal_ratio, chunk, efficiency, blocked, clear,
                                    cycle=cycle, hours=h)
                                hz *= 1.-blocked
                                learned_minutes += h*60*support*(1.-blocked)
                                production *= space_heat_derate
                                space_heat += production*h
                                space_electric += power*h
                                heating_minutes += h*60*(1.-blocked)
                                high_minutes += h*60*(1.-blocked)*(compressor >= .85*chunk_cap)
                            stored,delivered=filtered_heat(stored,production+extra,h,m.get('heating_lag_hours',1.))
                            r,w=thermal_step(r,w,chunk['outdoor'],h,delivered,qw,m,draw,vent_delta,inlet_offset,
                                             chunk['local_hour'])
                            energy+=(power+extra+water_aux)*h;extra_energy+=(extra+water_aux)*h
                            water_aux_energy += water_aux*h
                            water_heat += (qw - water_aux) * h
                            water_minutes+=h*60 if dhw else 0
                            activity_start=chunk['start']+k*h*3600
                            activity_end=chunk['start']+(k+1)*h*3600
                            activity_mode='dhw' if dhw else 'heat' if power+extra>.02 else 'off'
                            inline=extra+water_aux
                            if activity and activity[-1].action == activity_mode and bool(activity[-1].inline_kw) == bool(inline):
                                prev = activity.pop()
                                inline = (prev.inline_kw * (prev.end - prev.start)
                                          + inline * (activity_end - activity_start)) / (activity_end - prev.start)
                                activity.append(Activity(prev.start, activity_end, activity_mode, inline,
                                                         prev.space_heat_kwh + production*h, prev.compressor_kwh + power*h))
                            else:
                                activity.append(Activity(activity_start, activity_end, activity_mode, inline,
                                                         production*h, power*h))
                            rate=differential_rate(distribution,q,m['compressor_heat_kw'])
                            target_delta=2.*rate
                            room_delta=target_delta+(room_delta-target_delta)*math.exp(-h/2.)
                            room1, room2 = room_pair(r, room_delta, extra_warmth)
                            cold=min(room1,room2);warm=max(room1,room2)
                            below=max(0,comfort_floor-cold)
                            coldest_room = min(coldest_room, cold)
                            cold_deficit += h * below
                            delivered_energy += h * delivered
                            above=max(0,warm-m['room_max_c']+uncertainty)
                            tank_below=max(0,m['tank_min_c']+1-w)
                            # The uncertainty buffer breaks ties between equal-cost plans.
                            comfort_risk+=h*(max(0,below-.02)**2+max(0,above-.02)**2)
                            deficits = (max(0., recovery_room_min-cold), max(0., warm-m['room_max_c']),
                                        math.sqrt(.1)*max(0., m['tank_min_c']-w))
                            violation += h * sum(d*d for d in deficits)
                            end_deficit = max(deficits)
                            if end_deficit > 1e-6:
                                worst = max(worst, end_deficit)
                                last_deficit = (activity_end - now) / 3600
                            penalty+=h*(1200*(below*below+above*above)+150*tank_below*tank_below
                                        +.05*(r-mean_room_target)**2+40*(extra+water_aux))
                            # At saturation, do not reward requesting temperatures
                            # far beyond measured emitter capacity indefinitely.
                            if compressor>=chunk_cap*.95:
                                excess=max(0,required-attainable_supply(ambient,chunk_cap,conductance)-3)
                                penalty+=h*.03*excess*excess
                            moment=chunk['start']+(k+1)*h*3600
                            if w>=m['tank_max_c']-.5:
                                pending=False
                                local=datetime.fromtimestamp(moment,zone)
                                if local.hour>=6:completed_day=local.date().isoformat()
                            crossed_deadline=next_deadline(moment-h*3600, str(zone))
                            if moment-h*3600<crossed_deadline<=moment+1e-5:
                                short=max(0,m['tank_max_c']-.5-w)
                                miss+=short;penalty+=300*short*short
                        cost+=electricity_kwh(energy,fan_kw,dt)*chunk['price'];auxiliary_energy+=extra_energy
                        pieces.append({**chunk,'activity':activity,'offset':offset,'dhw_mode':mode,
                            'space_heat_kwh':space_heat,'space_electric_kwh':space_electric,
                            'dhw_inline_kwh':water_aux_energy, 'dhw_heat_kwh':water_heat,
                            'cycle_heat_kwh':cycle[0], 'cycle_electric_kwh':cycle[1],
                            'space_heating_minutes':heating_minutes,'space_high_minutes':high_minutes,
                            'space_learned_minutes':learned_minutes,
                            'dhw_reason':reserve['dhw_reason'] if reserve['dhw']=='Normal' or mode=='Economy' else 'Scheduled DHW period',
                            'action':'dhw' if water_minutes else 'heat' if energy>.02*dt else 'off',
                            'room':r+sum(extra_warmth)/2,'room1':room1,'room2':room2,'water':w,
                            'compressor_kw':(energy-extra_energy)/dt,'inline_kw':extra_energy/dt,
                            'hz':hz,'degree_minutes':dm,'required_supply':required,
                            'supply':supply})
                        if blocked_minutes or clear_minutes:
                            pieces[-1].update(defrost_minutes=blocked_minutes,
                                              defrost_share=blocked_minutes/(dt*60),
                                              clear_share=clear_minutes/(dt*60))
                        if chunk['end'] == midnight:
                            pieces[-1]['reserve'] = {'building_c': r, 'tank_c': w,
                                                     'in_transit_kwh': stored * m['heating_lag_hours']}
                    if dispatch_target and not holding:
                        dispatch_error += abs(sum(q['space_heat_kwh'] for q in pieces)-dispatch_target[0]*(stop-cursor)/3600.)
                    if (not holding and strategy != 'previous' and mode == 'Normal'
                            and reserve['dhw'] == 'Economy' and not any(q['action'] == 'dhw' for q in pieces)):
                        # Normal only permits a native charge. Above the start
                        # threshold it has exactly the same trajectory as Economy.
                        # Prune a duplicate only if we actually tried both modes.
                        if 'Economy' in modes:
                            continue
                        # A dispatch projection (or a time-limited rollout) can
                        # prescribe Normal alone. Keep the heating trajectory.
                        mode = 'Economy'
                        for piece in pieces:
                            piece.update(dhw_mode=mode, dhw_reason=reserve['dhw_reason'])
                    if not holding:
                        penalty+=.015*abs(offset-previous.offset)+(.025 if mode!=previous.mode else 0)
                    command={'economic_pause':bool(mode=='Economy' and reserve.get('dhw_economic_pause')), 'start':cursor,'end':stop,'offset':offset,'dhw_mode':mode,
                             'locked':holding,'action':'dhw' if any(q['action']=='dhw' for q in pieces) else 'heat' if any(q['action']=='heat' for q in pieces) else 'off','reason':(reserve['dhw_reason'] if reserve['dhw']=='Normal' else 'Scheduled DHW period') if mode=='Normal' else 'Price and stored-heat optimisation'}
                    if supply_stop:
                        command['supply_limit_stop'] = supply_stop
                    if balancing:
                        command['capacity_balance'] = True
                    if protect and not balancing:
                        command['protect_heating_capacity'] = True
                    if (protect or drive_capacity) and not balancing and mode == 'Economy':
                        command['reason'] = 'Sustained compressor output is needed to protect room temperature'
                    if native_reference:
                        command['reason'] = 'Fixed heating curve and native degree minutes'
                    candidates.append(State(r,w,supply,heat,stored,dm,running,charging,pending,offset,mode,
                        cost,penalty,auxiliary_energy,miss,previous,command,pieces,completed_day=completed_day,violation=violation,room_delta=room_delta,comfort_risk=comfort_risk,offset_direction=(1. if offset>previous.offset else -1.) if offset!=previous.offset else previous.offset_direction,offset_changed=cursor if offset!=previous.offset else previous.offset_changed,
                        temporary_warmth=extra_warmth, worst_deficit=worst, end_deficit=end_deficit,
                        last_deficit_hours=last_deficit,coldest_room_c=coldest_room,
                        cold_deficit_degree_hours=cold_deficit,delivered_kwh=delivered_energy,
                        dispatch_error=dispatch_error, frost_cycle=frost_cycle))
        if not candidates:
            raise ValueError('No bounded joint plan found')
        if native_reference:
            beam = candidates
            cursor = stop
            continue
        progress = {id(n): metrics(n, (stop-now)/3600, n.shortfall+deadline_risk(n)) for n in candidates}
        limits = recovery_limits(progress.values(), m['response_uncertainty_c'])
        rank=lambda n: state_rank(n, progress[id(n)], limits)
        candidates.sort(key=rank)
        diverse={}
        for n in candidates:
            key=(round(n.room*10),round(n.water*2),round(n.dm/150),round(n.supply/3),round(n.stored),round(n.heat),n.mode,n.running,n.charging,n.pending,n.offset,round(n.room_delta*20),n.offset_direction,n.offset_changed)
            diverse.setdefault((key,n.frost_cycle),n)
        pool=list(diverse.values())
        # Preserve storage and degree-minute frontiers. Running/charging state
        # and pending commands are not interchangeable physical trajectories.
        selected=[]
        for mode in ('Economy','Normal'):
            group=[n for n in pool if n.mode==mode]
            if group:
                selected.append(group[0])
                for frontier in (max(group,key=lambda n:n.room+n.stored*.03),min(group,key=lambda n:n.room+n.stored*.03),max(group,key=lambda n:n.dm),min(group,key=lambda n:n.dm)):
                    if all(frontier is not q for q in selected):selected.append(frontier)
        for n in pool:
            if len(selected)>=width:break
            if all(n is not q for q in selected):selected.append(n)
        beam=sorted(selected,key=rank)
        cursor=stop
    completed = {id(n): metrics(n, (end-now)/3600, n.shortfall) for n in beam}
    limits = recovery_limits(completed.values(), m['response_uncertainty_c'])
    best=min(beam,key=lambda n: state_rank(n, completed[id(n)], limits))
    commands=[];command_slices=[];node=best
    while node.parent is not None:
        commands.append(node.command)
        command_slices.append(node.pieces)
        node=node.parent
    commands.reverse()
    command_slices.reverse()
    # Keep the original pieces for optimisation. Only display consumers
    # need one row per price/weather interval.
    pieces = [piece for group in command_slices for piece in group]
    index = 0
    output=[]
    efficiency_keys = ('space_heat_kwh', 'space_electric_kwh', 'space_heating_minutes',
                       'space_high_minutes', 'space_learned_minutes')
    for s in slots:
        first_index = index
        while index < len(pieces) and pieces[index]['start'] < s['end']:
            index += 1
        matches = pieces[first_index:index]
        if not matches:continue
        duration=sum(q['end']-q['start'] for q in matches)
        last=matches[-1]
        output.append({**s,**{k:last[k] for k in ('offset','dhw_mode','dhw_reason','room','room1','room2','water','hz','degree_minutes','required_supply','supply')},
            **{key:sum(q[key] for q in matches) for key in efficiency_keys},
            'dhw_inline_kwh':sum(q['dhw_inline_kwh'] for q in matches),
            'dhw_heat_kwh':sum(q['dhw_heat_kwh'] for q in matches),
            'cycle_heat_kwh':sum(q['cycle_heat_kwh'] for q in matches),
            'cycle_electric_kwh':sum(q['cycle_electric_kwh'] for q in matches),
            'compressor_kw':sum(q['compressor_kw']*(q['end']-q['start']) for q in matches)/duration,
            'inline_kw':sum(q['inline_kw']*(q['end']-q['start']) for q in matches)/duration,
            'activity':[{'start':a.start,'end':a.end,'action':a.action,'inline_kw':a.inline_kw}
                        for q in matches for a in q['activity']],
            'action':'dhw' if any(q['action']=='dhw' for q in matches) else 'heat' if any(q['action']=='heat' for q in matches) else 'off'})
        if first.frost_cycle and s['start'] < frost['end']:
            output[-1]['defrost_minutes'] = sum(q.get('defrost_minutes', 0.) for q in matches)
        if 'reserve' in last:
            output[-1]['reserve'] = last['reserve']
    space = {key:sum(q[key] for q in output) for key in efficiency_keys}
    space['cop'] = space['space_heat_kwh']/space['space_electric_kwh'] if space['space_electric_kwh'] else None
    space['part_load_minutes'] = space['space_heating_minutes'] - space['space_high_minutes']
    space['starts'] = 0
    last_mode = ('dhw' if sample['mode'] == 'Hot water' else 'heat') if sample['compressor_on'] else 'off'
    for row in output:
        for event in row['activity']:
            space['starts'] += int(last_mode == 'off' and event['action'] == 'heat')
            last_mode = event['action']
    # A cold start can recover before the first chart interval ends. Keep the
    # costed first command applicable while the measured rooms are on track.
    recovery = (min(rooms) < recovery_room_min or max(rooms) > m['room_max_c']
                or water < m['tank_min_c'] or best.worst_deficit > 0.)
    # Delivered heat minus the change stored in the building is the net loss
    # after gains. This includes varying outdoor temperature and airflow.
    heat_balance = {'hours': (end - now) / 3600, 'comfort_floor_c': comfort_floor, 'coldest_room_c': best.coldest_room_c,
                    'recovery_margin_c': margin, 'recovery_floor_c': recovery_room_min,
                    'end_room_c': cold_room(best), 'deficit_degree_hours': best.cold_deficit_degree_hours,
                    'delivered_kwh': best.delivered_kwh,
                    'net_heat_loss_kwh': best.delivered_kwh - (best.room - room) * m['thermal_capacity_kwh_per_k']}
    current=next((c for c in commands if c['start']<=max(now,earliest)<c['end']),commands[0])
    reason=('Recovering comfort and reserves' if recovery else 'Preparing hot water in a planned charging window' if current['dhw_mode']=='Normal'
            else 'Balancing electricity price, stored heat and indoor comfort')
    return {'status':'Adaptive schedule','planner':'joint','message':reason,'steps':output,'commands':commands,
        '_command_slices': command_slices,
        'model':m,'initial_room':initial_room,'initial_water':water,'horizon_end':end,'model_cost':best.cost,
        'terminal_state': {'room_c': best.room, 'tank_c': best.water, 'in_transit_kwh': heat_in_transit(best)},
        'heat_balance':heat_balance,
        'inline_kwh':best.aux,'compressor_only':best.aux<.01,'dhw_auxiliary_uncertain':aux_limit>0,'recovery_plan':recovery,'constraint_violation_score':best.violation,
        'dhw_deadline_shortfall_c':best.shortfall,'emitter':calibration,
        'planning':{'defer_until':strategy.until if isinstance(strategy,DeferHeat) else None,'strategy':'beam' if strategy is None else ('defer-bridge' if strategy.bridge else 'defer')+' until '+str(int(strategy.until)) if isinstance(strategy,DeferHeat) else 'dispatch projection' if heat_schedule else 'native heating curve' if native_reference else 'price-aware '+str(strategy),'expanded':expanded,'command_period_seconds':COMMAND_SECONDS,'command_not_before':earliest,
            'initial_state':{**sample,'rooms':rooms,'water':water,'dhw_mode':native_mode.state,'offset_grid':levels,
                             'stored_heat_kw': stored_heat, 'temporary_heat': temporary},
            'capacity_balance':balance,
            'shunt_condition': shunt[0] if shunt else None,
            'actuator_roles':{'degree_minutes':{'offset':C1,'target':REQUIRED,'supply':SUPPLY},
                'secondary':{'offset':C2,'target':'sensor.vp_calculated_supply_climate_system_2','role':'mixing-valve target; indirect load on primary circuit'}},
            'search_limited':limited,'comfort_margin_c':uncertainty,'known_hours':(end-now)/3600,'frequency_limit':m.get('air_limit'),'available_compressor_heat_kw':cap,'frequency_reference_hz':reference_hz,'short_horizon':end-now<21600,
            'native_tank_goal_limited':native_goal_limited,'requested_tank_target_c':requested_tank_target,'terminal_heat_value_sek_per_kwh':heat_price,
            'terminal_market_price': tail_price, 'terminal_water_heat_value_sek_per_kwh': water_heat_price,
            'terminal_space_cop': recovery_space_cop, 'terminal_water_cop': recovery_water_cop,
            'heat_basis':building.get('capacity_source', building.get('source')) if validated or building.get('sustained_heat_kw') is not None else 'Frequency-based nominal heat; not metered',
            'building_heat_loss':building, 'space_heat':space,
            'available_building_heat_kw':native_capacity(slots[0])*heat_ratio(slots[0])},
        'selection_score':[best.violation,best.cost+terminal(best)],
        'morning_shortfall':best.shortfall,'comfort_risk':best.comfort_risk,'recovery':asdict(completed[id(best)]),
        'objective_components':{'electricity':best.cost,'control_penalties':best.penalty,'terminal_reserve':terminal(best)},
        'offset_response':response}
