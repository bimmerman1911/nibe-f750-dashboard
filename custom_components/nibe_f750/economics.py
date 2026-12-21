"""Compare electricity costs at equivalent comfort and recovery."""
from dataclasses import asdict, dataclass, replace
from math import sqrt

EPSILON = 1e-8
RECOVERY_TIME_MARGIN_H = .5
MORNING_MARGIN_C = .1


def electricity_kwh(pump_kwh, fan_kw, hours):
    """Compressor and inline energy plus the fan, even during compressor stops."""
    return pump_kwh + fan_kw * hours


def interval_kwh(row, hours):
    return electricity_kwh((row['compressor_kw'] + row['inline_kw']) * hours,
                           row.get('ventilation_fan_kw', 0.), hours)


def recovery_kwh(space_heat, water_heat, space_cop, water_cop):
    """Marginal electricity for a change in retained room and tank heat."""
    return space_heat / space_cop + water_heat / water_cop


@dataclass(frozen=True, slots=True)
class Recovery:
    rms_deficit_c: float
    worst_deficit_c: float
    end_deficit_c: float
    last_deficit_hours: float
    morning_shortfall_c: float

    @classmethod
    def measured(cls, violation, hours, worst, end, last_deficit, morning):
        return cls(sqrt(max(0., violation) / max(hours, EPSILON)), worst, end, last_deficit, morning)

    @classmethod
    def from_plan(cls, plan):
        recovery = plan.get('recovery')
        if recovery is not None:
            return cls(**recovery)
        # Plans supplied without a trajectory summary retain strict scoring.
        return cls.measured(plan['constraint_violation_score'], 1., 0., 0., 0., plan['morning_shortfall'])

    def misses(self, limits):
        comfort = (max(0., self.rms_deficit_c - limits.rms_deficit_c)
                   + max(0., self.worst_deficit_c - limits.worst_deficit_c)
                   + max(0., self.end_deficit_c - limits.end_deficit_c))
        # Time beyond the recovery deadline is a separate requirement while
        # still keeping cost at the same position in all comparison keys.
        late = max(0., self.last_deficit_hours - limits.last_deficit_hours)
        return (comfort, late), max(0., self.morning_shortfall_c - limits.morning_shortfall_c)


def recovery_limits(candidates, uncertainty):
    """Set a comparable recovery deadline from evaluated trajectories.

    Exact limits apply when feasible. Where capacity is insufficient, require
    comparable depth, duration and morning reserve before comparing cost.
    """
    candidates = list(candidates)
    margin = min(.10, max(.03, uncertainty / 2))
    best_rms = min(c.rms_deficit_c for c in candidates)
    if best_rms <= EPSILON:
        rms_limit = EPSILON
        worst_limit = EPSILON
        end_limit = EPSILON
        deadline = 0.
        candidates = [c for c in candidates if c.rms_deficit_c <= rms_limit]
    else:
        rms_limit = best_rms + margin
        candidates = [c for c in candidates if c.rms_deficit_c <= rms_limit]
        worst_limit = min(c.worst_deficit_c for c in candidates) + margin
        candidates = [c for c in candidates if c.worst_deficit_c <= worst_limit]
        end_limit = min(c.end_deficit_c for c in candidates) + margin
        candidates = [c for c in candidates if c.end_deficit_c <= end_limit]
        deadline = min(c.last_deficit_hours for c in candidates) + RECOVERY_TIME_MARGIN_H
        candidates = [c for c in candidates if c.last_deficit_hours <= deadline]
    morning = min(c.morning_shortfall_c for c in candidates)
    morning_limit = EPSILON if morning <= EPSILON else morning + MORNING_MARGIN_C
    return Recovery(rms_limit, worst_limit, end_limit, deadline, morning_limit)


def room_heat_shortfall(balance, reference):
    """Measure extra exposure to the cold-room comfort floor over a full plan."""
    floor = balance['comfort_floor_c']
    average_deficit = (balance['deficit_degree_hours'] - reference['deficit_degree_hours']) / balance['hours']
    return max(0., max(average_deficit, min(floor, reference['coldest_room_c']) - balance['coldest_room_c'],
                       min(floor, reference['end_room_c']) - balance['end_room_c']) - EPSILON)


def selection_key(plan, limits=None, room_reference=None):
    """Rank feasible or comparable recoveries by electricity and terminal cost."""
    recovery = Recovery.from_plan(plan)
    constraint, morning = (recovery.misses(limits) if limits else
                           ((recovery.rms_deficit_c, recovery.last_deficit_hours), recovery.morning_shortfall_c))
    room_shortfall = room_heat_shortfall(plan['heat_balance'], room_reference) if room_reference else 0.
    cost = plan['selection_score'][1] if 'selection_score' in plan else plan['model_cost']
    return (constraint, (morning, room_shortfall), cost, plan.get('comfort_risk', 0.), plan['inline_kwh'],
            plan.get('objective_components', {}).get('control_penalties', 0.))


def plan_limits(plans, model, *, now=None, deadline=None):
    """Re-evaluate comfort, carrying an earlier deadline only while reachable."""
    candidates = [Recovery.from_plan(plan) for plan in plans]
    limits = recovery_limits(candidates, model.get('response_uncertainty_c', .1))
    if now is not None and deadline is not None and now < deadline < now + limits.last_deficit_hours * 3600:
        carried = replace(limits, last_deficit_hours=(deadline - now) / 3600)
        if any(candidate.misses(carried) == ((0., 0.), 0.) for candidate in candidates):
            return carried
    return limits


def publish_recovery(plan, limits, now):
    """Expose the current trajectory's limits to both dispatch and the next replan."""
    planning = plan['planning']
    planning['recovery_limits'] = asdict(limits)
    deadline = now + limits.last_deficit_hours * 3600
    planning['recovery_deadline'] = deadline if now < deadline <= plan['horizon_end'] else None
