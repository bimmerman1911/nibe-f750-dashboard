"""Full-horizon heat dispatch on the native command clock."""
from dataclasses import dataclass
from math import exp, inf, isfinite

from .coordination import COMMAND_SECONDS, COMMIT_SECONDS
from .native import attainable_supply
from .economics import interval_kwh
from .native_curve import HeatingCurve
from .space_heat import space_heating_estimate


@dataclass(frozen=True)
class HeatSchedule:
    heat_kw: tuple
    scale: float = 1.


class Problem:
    """Small sparse mixed-integer model passed to the native solver in one batch."""
    def __init__(self):
        self.lower, self.upper, self.cost, self.binary = [], [], [], []
        self.row_lower, self.row_upper = [], []
        self.starts, self.indices, self.values = [0], [], []
        self.fixed_cost = 0.

    def variable(self, lower=0., upper=inf, cost=0., binary=False):
        index = len(self.cost)
        self.lower.append(lower)
        self.upper.append(upper)
        self.cost.append(cost)
        self.binary.append(binary)
        return index

    def row(self, terms, lower, upper):
        for variable, coefficient in terms:
            if coefficient:
                self.indices.append(variable)
                self.values.append(coefficient)
        self.starts.append(len(self.indices))
        self.row_lower.append(lower)
        self.row_upper.append(upper)

    def equal(self, terms, value):
        self.row(terms, value, value)

    def solve(self, seconds):
        import highspy
        import numpy as np

        h = highspy.Highs()
        h.setOptionValue('output_flag', False)
        h.setOptionValue('time_limit', max(.05, seconds))
        h.setOptionValue('mip_rel_gap', .001)
        # A job can be called from different executor threads over its lifetime.
        # Use the HiGHS default scheduler and bound each call by its own deadline.
        model = highspy.HighsLp()
        model.num_col_, model.num_row_ = len(self.cost), len(self.row_lower)
        model.col_cost_, model.col_lower_, model.col_upper_ = self.cost, self.lower, self.upper
        model.offset_ = self.fixed_cost
        model.row_lower_, model.row_upper_ = self.row_lower, self.row_upper
        model.integrality_ = [highspy.HighsVarType.kInteger if b else highspy.HighsVarType.kContinuous
                              for b in self.binary]
        model.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
        model.a_matrix_.start_ = np.asarray(self.starts, dtype=np.int32)
        model.a_matrix_.index_ = np.asarray(self.indices, dtype=np.int32)
        model.a_matrix_.value_ = np.asarray(self.values, dtype=float)
        if h.passModel(model) != highspy.HighsStatus.kOk:
            raise RuntimeError('HiGHS could not load heat dispatch')
        h.run()
        solution = h.getSolution()
        info = h.getInfo()
        diag = {'status': h.modelStatusToString(h.getModelStatus()), 'solve_seconds': round(h.getRunTime(), 3),
                'model': 'Heat and compressor dispatch with fixed DHW availability and ventilation'}
        if not solution.value_valid or info.primal_solution_status != highspy.SolutionStatus.kSolutionStatusFeasible:
            return None, diag
        diag['dispatch_objective_sek'] = info.objective_function_value
        if isfinite(info.mip_dual_bound):
            diag['dispatch_lower_bound_sek'] = info.mip_dual_bound
            diag['dispatch_gap_sek'] = max(0., info.objective_function_value-info.mip_dual_bound)
        return solution.col_value, diag


def _available_seconds(piece):
    """Space heating is possible only outside the replay's DHW activity."""
    return sum(a.end - a.start for a in piece['activity'] if a.action != 'dhw')


@dataclass(frozen=True, slots=True)
class HeatingEnergy:
    heat_kwh: float
    electricity_kwh: float
    cost: float
    available_seconds: float
    price_seconds: float


def heating_energy(pieces):
    """Keep actual consumption and potential buying time on their own tariffs."""
    heat = electricity = cost = seconds = price_seconds = 0.
    for row in pieces:
        available = _available_seconds(row)
        heat += row['space_heat_kwh']
        electricity += row['space_electric_kwh']
        cost += row['price'] * row['space_electric_kwh']
        seconds += available
        price_seconds += row['price'] * available
    return HeatingEnergy(heat, electricity, cost, seconds, price_seconds)


def _aligned(command, pieces):
    cursor = command['start']
    for row in pieces:
        if (row['start'] != cursor or row['end'] <= cursor
                or row['locked'] != command['locked']):
            return False
        cursor = row['end']
    return bool(pieces) and cursor == command['end']


def dispatch(reference, model, min_hz, max_hz, seconds, requirements=None):
    """Optimise all writable blocks, conditional on the replay's DHW/fan use.

    The electrical curve is a convex envelope within each running interval.
    Its bound is for this dispatch model. Native offset quantisation, frost,
    DHW hysteresis and switch timing require the subsequent detailed replay.
    """
    requirements = requirements or reference
    trace = reference.get('_command_slices')
    goals = requirements.get('_command_slices')
    if not trace or not goals or len(trace) != len(reference['commands']) or len(trace) != len(goals):
        return None, {'status': 'Replay has no matching command trace'}
    initial = reference['planning']['initial_state']
    model = {**model, **reference['model']}
    hours_lag = model.get('heating_lag_hours', 1.)
    loss = model['heat_loss_kw_per_k']
    mass = model['thermal_capacity_kwh_per_k']
    conductance = reference['emitter']['conductance_kw_per_k']
    reference_hz = model.get('frequency_reference_hz', max_hz)
    floor = reference['heat_balance']['comfort_floor_c']
    old_stored = initial['stored_heat_kw']
    old_rooms = tuple(initial['rooms'])
    old_room = sum(old_rooms)/2.
    old_on = float(initial['compressor_on'] and initial['mode'] == 'Heating')
    offset_response = reference.get('offset_response', {})
    curve = HeatingCurve(**offset_response['curve'])
    heating_hours = offset_response['supply_response']['heating_hours'] or .5
    start_dm = offset_response.get('start_dm', -60.)
    theta = offset_response.get('theta', (.35,.25,.75,0.))
    carry = max(0., min(.98, theta[2]))
    old_temp = old_inventory = old_running = None
    variables = []
    writable = False
    problem = Problem()
    for command, pieces, required in zip(reference['commands'], trace, goals):
        start, end = command['start'], command['end']
        duration = end - start
        hours = duration/3600.
        if not _aligned(command, pieces) or not _aligned(command, required):
            return None, {'status': 'Replay has a gap or mismatched command boundary'}
        rows = [(row, row['end'] - row['start']) for row in pieces]
        available = [(row, _available_seconds(row)) for row in pieces]
        unlocked = not command['locked']
        share = min(1., sum(dt for _, dt in available) / duration)
        water = 1. - share
        q_base = sum(row['space_heat_kwh'] for row in pieces) / hours
        # Locked consumption, DHW, fan and addition stay on their actual
        # tariff. Only unlocked space-compressor electricity is replaceable.
        problem.fixed_cost += sum(row['price'] * (
            interval_kwh(row, row['dt'])
            - (row['space_electric_kwh'] if unlocked else 0.)) for row in pieces)
        bt12 = sum((row['supply']+1.5)*dt for row,dt in rows)/duration
        base_loss = loss + sum(row.get('ventilation_loss_delta',0.)*dt for row,dt in rows)/duration
        # Mean water temperature moves towards the emitter equilibrium at the
        # chosen speed. Carry over the replay's water temperature for the lag.
        water_lag = (1.-exp(-hours/heating_hours))/(hours/heating_hours)
        levels = []
        for fraction in (.01, .35, .50, .65, .80, 1.):
            power = heat = 0.
            for row,dt in available:
                if not dt:
                    continue
                limit = row.get('ventilation_max_hz',max_hz)
                speed = max(min_hz, limit*fraction)
                nominal = model['compressor_heat_kw'] * speed / reference_hz
                equilibrium = attainable_supply(row['room'], nominal, conductance) + 1.5
                condenser = min(75., max(20., water_lag*(row['supply']+1.5) + (1.-water_lag)*equilibrium))
                output = row.get('sustained_heat_kw', model['compressor_heat_kw']*limit/max_hz)*speed/limit
                table = model.get('_space_heat_tables',{}).get(row.get('ventilation_airflow_m3h',model.get('_space_heat_flow')))
                output, watts, _ = space_heating_estimate(
                    speed, condenser, output, row, table,
                    row.get('defrost_share', 0.), row.get('clear_share', 0.))
                heat += output*dt
                power += watts*row['price']*dt/3600.
            levels.append((heat/duration,power))
        if q_base > 0.:
            # Retain this achievable operating point through linearisation.
            base_cost = sum(row['space_electric_kwh'] * row['price'] for row in pieces)
            levels.append((q_base, base_cost))
        cap = max(level[0] for level in levels)
        room_end = pieces[-1]['room1'], pieces[-1]['room2']
        end_mean = sum(room_end)/2.
        minimum = min(floor, required[-1]['room1'], required[-1]['room2'])
        floor_at_end = minimum + (end_mean-min(room_end))
        if end == reference['horizon_end']:
            # Keep essentially the same useful heat at the end of the price
            # horizon. Replay additionally checks the individual rooms/tank.
            final = required[-1]
            floor_at_end = max(floor_at_end, min(final['room1'],final['room2'])-.04+(end_mean-min(room_end)))
        room = problem.variable(floor_at_end, max(end_mean, model['room_max_c']-(max(room_end)-end_mean)))
        inventory = problem.variable(0., inf)
        lag = exp(-hours/hours_lag) if hours_lag else 0.
        mean_lag = (1.-lag)*hours_lag/hours if hours_lag else 0.
        cooling = exp(-max(.001,base_loss)*hours/mass)
        room_gain = (1.-cooling)/max(.001,base_loss)
        q = problem.variable() if unlocked else problem.variable(q_base,q_base)
        variables.append((q, water, command['dhw_mode']))
        old_q = old_stored
        predicted_baseline = cooling*old_room + room_gain*(mean_lag*old_q + (1.-mean_lag)*q_base)
        room_terms = [(room,1.),(q,-room_gain*(1.-mean_lag))]
        inv_terms = [(inventory,1.),(q,-(1.-lag))]
        room_rhs = end_mean-predicted_baseline
        if old_temp is None:
            room_rhs += cooling*old_room + room_gain*mean_lag*old_q
            inv_rhs = lag*old_q
        else:
            room_terms.extend(((old_temp,-cooling),(old_inventory,-room_gain*mean_lag)))
            inv_terms.append((old_inventory,-lag))
            inv_rhs = 0.
        problem.equal(room_terms,room_rhs)
        problem.equal(inv_terms,inv_rhs)
        old_room, old_temp, old_inventory = end_mean, room, inventory
        old_stored = lag*old_q+(1.-lag)*q_base
        if unlocked:
            on = problem.variable(0., float(share>0.), binary=True)
            ramp = problem.variable(0.,1.)
            weights = [problem.variable(0.,1.,cost=price) for _,price in levels]
            problem.equal([(w,1.) for w in weights]+[(on,-1.)],0.)
            problem.equal([(q,1.)]+[(w,-heat) for w,(heat,_) in zip(weights,levels)],0.)
            # A compressor restart loses output while degree minutes cross
            # the threshold and frequency ramps. The first unlocked interval
            # also accounts for the currently measured positive backlog.
            if old_running is None:
                problem.row([(ramp,1.),(on,-1.)],-old_on,inf)
            else:
                problem.row([(ramp,1.),(on,-1.),(old_running,1.)],0.,inf)
            problem.row([(ramp,1.),(on,-1.)],-inf,0.)
            start_backlog = initial['dm'] if old_running is None else 0.
            outside = sum(row['outdoor']*dt for row,dt in rows)/duration
            max_target = curve.target(outside, initial['offset_grid'][-1])
            best_supply_error = max(1., max_target-(bt12-1.5))
            blocked_minutes = max(0.,start_backlog-start_dm)/best_supply_error
            ramp_minutes = 2. + carry*8.
            start_loss = min(.85,(blocked_minutes+ramp_minutes)/max(1.,hours*60.*share))
            startup_loss = min(start_loss*cap, cap-q_base)
            problem.row([(q,1.),(on,-cap),(ramp,startup_loss if startup_loss > 1e-8 else 0.)],-inf,0.)
            old_running = on
            writable = True
        else:
            old_on = float(pieces[-1]['activity'][-1].action == 'heat')
    if not writable:
        return None, {'status': 'All commands held by the write gate'}
    solution, diag = problem.solve(seconds)
    if solution is None:
        return None, diag
    return HeatSchedule(tuple((cmd['start'], max(0.,solution[q]), water, mode)
                              for cmd,(q,water,mode) in zip(reference['commands'],variables))), diag


def modulation_trials(reference, levels):
    """Try a single native curve adjustment across a high-load run and a stop.

    Compare both orders, even at identical tariffs. Lower compressor lift
    and fewer starts may make continuous operation cheaper. This only
    proposes offsets. The native simulation determines the resulting speed.
    """
    commands = reference['commands']
    spans = []
    for i, (cmd, pieces) in enumerate(zip(commands, reference['_command_slices'])):
        if cmd['locked']:
            continue
        high = 60 * sum(row['space_high_minutes'] for row in pieces)
        available = sum(_available_seconds(row) for row in pieces)
        if high > 0 and high >= available / 2:
            kind, seconds = 'high', high
        elif cmd['action'] == 'off' and not any(row.get('defrost_minutes') for row in pieces):
            kind, seconds = 'off', available
        else:
            continue
        # A hot-water charge or brief modulation can split one heating run.
        if (spans and spans[-1][0] == kind and
                cmd['start'] - commands[spans[-1][2]]['end'] <= 2 * COMMIT_SECONDS):
            _, start, _, prior = spans.pop()
            spans.append((kind, start, i, prior + seconds))
        else:
            spans.append((kind, i, i, seconds))

    windows = []
    for a, b in zip(spans, spans[1:]):
        if a[0] == b[0] or min(a[3], b[3]) < COMMAND_SECONDS:
            continue
        first, stop = a[1], b[2] + 1
        if (commands[b[1]]['start'] - commands[a[2]]['end'] > 2 * COMMIT_SECONDS
                or any(c['locked'] for c in commands[first:stop])):
            continue
        # Prioritise the largest overlap in movable heating and idle time.
        windows.append((min(a[3], b[3]), first, stop))
    windows.sort(key=lambda w: -w[0])
    neutral = min(range(len(levels)), key=lambda i: abs(levels[i]))
    # Spread the small replay allowance across different periods first.
    for index in (neutral, neutral - 1, neutral + 1):
        if not 0 <= index < len(levels):
            continue
        for _, first, stop in windows[:3]:
            if all(c['offset'] == levels[index] for c in commands[first:stop]):
                continue
            yield [dict(c, offset=levels[index]) if first <= i < stop else dict(c)
                   for i, c in enumerate(commands)]


def transfers(reference, levels, schedule=None):
    """Translate candidate price shifts into paired native command edits."""
    commands = reference['commands']
    if not commands:
        return
    predicted = {t:q for t,q,_,_ in schedule.heat_kw} if schedule else {}
    energy = [heating_energy(pieces) for pieces in reference['_command_slices']]
    decay = reference['model']['heat_loss_kw_per_k']/reference['model']['thermal_capacity_kwh_per_k']
    candidates = []
    for i, current in enumerate(commands[1:], 1):
        if current['locked'] or current['offset'] <= commands[i-1]['offset']:
            continue
        # A demand increase after a coast is where heat moved across a
        # price boundary is most likely to avoid a high-speed recovery.
        if not any(c['action']=='off' for c in commands[max(0,i-3):i]):
            continue
        for width in range(2,min(10,len(commands)-i)+1):
            source = range(i,i+width)
            if any(commands[k]['locked'] for k in source) or sum(energy[k].heat_kwh for k in source) <= .03:
                continue
            electricity = sum(energy[k].electricity_kwh for k in source)
            source_cost = sum(energy[k].cost for k in source)
            for dest in range(1,i-width+1):
                target = range(dest,dest+width)
                if any(commands[k]['locked'] or energy[k].heat_kwh > .08 for k in target):
                    continue
                available = sum(energy[k].available_seconds for k in target)
                if not available:
                    continue
                distance = (current['start']-commands[dest]['start'])/3600.
                destination_price = sum(energy[k].price_seconds for k in target) / available
                saving = source_cost - electricity * destination_price * exp(decay*distance)
                if saving <= 0.:
                    continue
                wanted = sum(predicted.get(commands[k]['start'],0.) for k in target)/width
                candidates.append((saving + min(1.,wanted)*.025, i, dest, width))
    # Round-robin across prices, lead times and widths. The native replay,
    # including reserve and actuator commitment, determines whether they work.
    ordered = sorted(candidates, reverse=True)
    buckets = {}
    for opportunity in ordered:
        _, start, dest, width = opportunity
        buckets.setdefault((start, width, (start-dest)//3), []).append(opportunity)
    while buckets:
        for key in list(buckets):
            _, start, dest, width = buckets[key].pop(0)
            if not buckets[key]:
                del buckets[key]
            for trim in (-2.,0.,2.):
                adjusted = [dict(c) for c in commands]
                for i in range(width):
                    wanted = commands[start+i]['offset']+trim
                    adjusted[dest+i]['offset'] = min(levels,key=lambda value:abs(value-wanted))
                    adjusted[start+i]['offset'] = levels[0]
                yield adjusted
