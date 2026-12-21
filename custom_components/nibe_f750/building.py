"""Learn overnight heat balance and sustained compressor output from myUplink."""
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from math import exp, isfinite, sqrt
from statistics import median
from zoneinfo import ZoneInfo

from .adaptive import LAGS, filtered_heat
from .defrost import DROP, DefrostHistory
from .air_limit import AirLimit, IDS as AIR_IDS, INLET
from .airflow import BS1, FAN_SPEED, FLOW, airflow, observed_mode, snapshot_at
from .engine import PRIORITY, ROOM1, ROOM2, SUPPLY, fresh, number
from .predictive import ACTIVE_COMPRESSOR_HEAT_KW, DEFAULTS, GAIN_BLOCK_HOURS
from .space_heat import SpaceHeatHistory, compressor_kw

OUTLET = 'sensor.vp_extract_air_bt21'
CONDENSER = 'sensor.vp_condenser_bt12'
EVAPORATOR = 'sensor.vp_evaporator_bt16'
BT1 = 'sensor.vp_current_outd_temp_bt1'
FREQUENCY = 'sensor.vp_current_compressor_frequency'
MAXIMUM = 'sensor.vp_max_compressor_frequency'
INLINE = 'sensor.vp_power_internal_add_heat'
DM = 'sensor.vp_degree_minutes_2'
STATUS = ('sensor.vp_status', 'sensor.vp_status_compressor')
IDS = (*AIR_IDS, ROOM1, ROOM2, OUTLET, CONDENSER, BT1, MAXIMUM, INLINE,
       FAN_SPEED, BS1, DROP, 'sensor.vp_hot_gas_bt14', *STATUS)
TEMPERATURES = (INLET, OUTLET, CONDENSER)
HEARTBEAT = (*TEMPERATURES, FREQUENCY, DM, SUPPLY)
SUSTAINED_COMPRESSOR_HEAT_KW = 2.0
SUSTAINED_REFERENCE_HZ = 70.
AIR_HEAT = .00034  # kW per (m³/h × K)
REFERENCE_FLOW = 150.  # The persistent HLC is expressed at this airflow.
HISTORY_VERSION = 8
GAIN_DAYS = 21
GAIN_BLOCKS = 24 // GAIN_BLOCK_HOURS


@dataclass(frozen=True)
class Reading:
    time: float
    rooms: tuple[float, float]
    outside: float
    heat: float | None
    inline: float
    frequency: float
    limit: float
    flow: float | None
    supply: float
    demand: bool
    defrost: bool
    dhw: bool
    electric_kw: float | None = None
    inlet: float | None = None
    bt12: float | None = None
    evaporator: float | None = None
    mode: int | None = None
    reported_limit: float | None = None


def reading(states, now, *, air_limit=None):
    def value(entity):
        state = states.get(entity)
        return number(state.state) if fresh(state, now) else None

    rooms = (value(ROOM1), value(ROOM2))
    outside, frequency, limit, supply, minutes, inline = (
        value(entity) for entity in (BT1, FREQUENCY, MAXIMUM, SUPPLY, DM, INLINE)
    )
    priority = states.get(PRIORITY)
    status = [states[entity].state.lower() for entity in STATUS if fresh(states.get(entity), now)]
    if (None in (*rooms, outside, frequency, limit, supply, minutes, inline)
            or not fresh(priority, now) or not status
            or priority.state not in ('Heating', 'Hot water', 'Off')):
        return None
    if not (all(5 <= room <= 35 for room in rooms) and -45 <= outside <= 40
            and 0 <= frequency <= 150 and 20 <= limit <= 150 and 5 <= supply <= 90 and 0 <= inline <= 10):
        return None
    defrost = any('defrost' in state or 'avfrost' in state for state in status)
    dhw = priority.state == 'Hot water'
    flow = airflow(states, now)
    effective = air_limit.operating_limit(states, now, limit, frequency) if air_limit else limit
    inlet, outlet, condenser = (value(entity) for entity in TEMPERATURES)
    if not (condenser is not None and 10 <= condenser <= 80
            and states[CONDENSER].attributes.get('unit_of_measurement') in ('°C', 'C')):
        condenser = None
    electric = 0. if frequency == 0 else compressor_kw(frequency, condenser) if condenser is not None else None
    evaporator = value(EVAPORATOR)
    if not (evaporator is not None and -40 <= evaporator <= 40
            and states[EVAPORATOR].attributes.get('unit_of_measurement') in ('°C', 'C')):
        evaporator = None
    heat = 0.
    if priority.state == 'Heating' and not defrost and frequency >= 20:
        if (flow is None or None in (inlet, outlet, condenser)
                or any(states[e].attributes.get('unit_of_measurement') not in ('°C', 'C') for e in TEMPERATURES)
                or not (5 <= inlet <= 40 and -35 <= outlet <= 45 and 10 <= condenser <= 80)):
            heat = None
        else:
            sensible = 1.206 * flow / 3600 * max(0., inlet - outlet)
            heat = sensible + electric
    return Reading(now, rooms, outside, heat, inline, frequency, effective, flow, supply,
                   minutes <= -120, defrost, dhw, electric, inlet, condenser, evaporator,
                   observed_mode(states, now), limit)


@dataclass(frozen=True)
class Night:
    day: int
    hours: float
    degree_hours: float
    heat_kwh: float
    change: float
    coldest_change: float
    airflow_degree_hours: float | None = None  # integral of airflow × room/outdoor lift

    # Legacy nights recorded boundary storage at one hour only.
    delivered_by_lag: tuple[float, ...] | None = None

    def with_lag(self, lag):
        if self.delivered_by_lag is None:
            if lag != 1.:
                raise ValueError('Night has no heat inventory for this delay')
            return self
        return replace(self, heat_kwh=self.delivered_by_lag[LAGS.index(lag)])

    @property
    def reference_heat_kwh(self):
        if self.airflow_degree_hours is None:
            return self.heat_kwh
        return self.heat_kwh - AIR_HEAT * (self.airflow_degree_hours - REFERENCE_FLOW * self.degree_hours)


@dataclass(frozen=True)
class GainWindow:
    """Observed energy balance over one local time block, independent of any plan."""
    day: int
    block: int
    hours: float
    degree_hours: float
    ventilation_kwh: float
    change: float
    delivered: tuple[float, ...]

    def residual_kw(self, fit):
        # A positive residual means that, given the *actual* weather and
        # estimated delivered heat, the rooms ended up warmer than modelled.
        loss = fit.heat_loss_kw_per_k * self.degree_hours + self.ventilation_kwh
        heat = self.delivered[LAGS.index(fit.heating_lag_hours)]
        return (loss + fit.thermal_capacity_kwh_per_k * self.change - heat) / self.hours - fit.internal_gain_kw

    def valid(self):
        return (type(self.day) is int and 0 < self.day <= 3652059
                and type(self.block) is int and 0 <= self.block < GAIN_BLOCKS
                and 3.5 <= self.hours <= 4.25 and 5 <= self.degree_hours / self.hours <= 65
                and -100 <= self.ventilation_kwh / self.degree_hours / AIR_HEAT <= 350
                and abs(self.change) <= 2. and len(self.delivered) == len(LAGS)
                and all(0 <= q <= 8 * self.hours for q in self.delivered))


@dataclass(frozen=True)
class Capacity:
    end: float
    hours: float
    heat_kw: float
    outside: float
    supply: float
    flow: float
    limit: float
    defrost_fraction: float
    hz: float | None = None
    active_kw: float | None = None
    mode: int | None = None
    reported_limit: float | None = None


def _fit(nights, prior_h, prior_c, *, fixed_mass=False):
    """Fit Q = H × degree-hours + C × temperature change − gains × hours."""
    lift = [n.degree_hours / n.hours for n in nights]
    rates = [n.change / n.hours for n in nights]
    fit_mass = not fixed_mass and max(rates) - min(rates) >= .06
    center = median(lift)
    rows = [(1., (d - center) / 10.) for d in lift]
    prior = (prior_h * center, 10. * prior_h)
    targets = [n.reference_heat_kwh / n.hours - (0. if fit_mass else prior_c * rate)
               for n, rate in zip(nights, rates)]
    if fit_mass:
        rows = [(*row, 10. * rate) for row, rate in zip(rows, rates)]
        prior = (*prior, prior_c / 10.)
    penalty = (.04, .12, .18)
    columns = range(len(prior))
    weights = [1.] * len(rows)
    for _ in range(3):
        matrix = [
            [sum(w * r[i] * r[j] for w, r in zip(weights, rows)) + (penalty[i] if i == j else 0.)
             for j in columns]
            + [sum(w * r[i] * q for w, r, q in zip(weights, rows, targets)) + penalty[i] * prior[i]]
            for i in columns
        ]
        for i in columns:
            pivot = max(range(i, len(prior)), key=lambda j: abs(matrix[j][i]))
            matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
            divisor = matrix[i][i]
            matrix[i] = [v / divisor for v in matrix[i]]
            for j in columns:
                if j != i:
                    factor = matrix[j][i]
                    matrix[j] = [a - factor * b for a, b in zip(matrix[j], matrix[i])]
        fitted = [r[-1] for r in matrix]
        base, slope = fitted[:2]
        h, c = slope / 10., fitted[2] * 10. if fit_mass else prior_c
        gain = h * center - base
        errors = [abs(sum(coefficient * value for coefficient, value in zip(fitted, r)) - q)
                  for r, q in zip(rows, targets)]
        weights = [min(1., .25 / max(error, 1e-6)) for error in errors]
    if .02 <= h <= .6 and (not fit_mass or 3 <= c <= 70) and -1.5 <= gain <= 2.5:
        return h, c, gain
    if fit_mass:
        # Room drift can be strongly correlated with the weather. If the
        # joint fit is unphysical, try the slope at the existing mass.
        return _fit(nights, prior_h, prior_c, fixed_mass=True)
    return None


def _temperature_change(night, model):
    loss, thermal_mass, gain = model
    return (night.reference_heat_kwh - loss * night.degree_hours + gain * night.hours) / thermal_mass


def _toward(current, target, step):
    return current + max(-step, min(step, target - current))


def _night_score(nights, model):
    predictions = [_temperature_change(n.with_lag(model.heating_lag_hours), model.coefficients())
                   for n in nights]
    errors = [p - n.change for p, n in zip(predictions, nights)]
    # Optimism is the dangerous direction. Check both the mean room and
    # the change in the colder of the two rooms at the night boundaries.
    cold = max(max(0., p - min(n.change, n.coldest_change)) for p, n in zip(predictions, nights))
    return {'mae_c': sum(map(abs, errors)) / len(errors), 'bias_c': sum(errors) / len(errors),
            'worst_c': max(map(abs, errors)), 'cold_risk_c': cold}


@dataclass(frozen=True)
class HeatBalance:
    heat_loss_kw_per_k: float
    thermal_capacity_kwh_per_k: float
    internal_gain_kw: float = 0.
    evaluated_day: int = 0
    validated_day: int = 0
    holdout_mae_c: float | None = None
    heating_lag_hours: float = 1.
    validation: dict | None = None

    def coefficients(self):
        return self.heat_loss_kw_per_k, self.thermal_capacity_kwh_per_k, self.internal_gain_kw

    def parameters(self):
        return {'heat_loss_kw_per_k': self.heat_loss_kw_per_k,
                'thermal_capacity_kwh_per_k': self.thermal_capacity_kwh_per_k,
                'internal_gain_kw': self.internal_gain_kw, 'heating_lag_hours': self.heating_lag_hours}

    def retire_legacy_loss(self, nights):
        """Retire the old five-night extra load without changing the saved HLC."""
        check = self.validation or {}
        if self.validated_day or self.internal_gain_kw >= 0 or check.get('accepted'):
            return self
        # Negative gains can compensate for missing losses or errors in
        # estimated heat. Keep only the amount supported by the full history.
        usable = [n for n in nights if n.airflow_degree_hours is not None
                  and (n.delivered_by_lag is not None or self.heating_lag_hours == 1.)]
        levels = [(self.heat_loss_kw_per_k * n.degree_hours +
                   self.thermal_capacity_kwh_per_k * n.change -
                   n.with_lag(self.heating_lag_hours).reference_heat_kwh) / n.hours for n in usable]
        level = min(0., median(levels)) if len(levels) >= 6 else 0.
        if level <= self.internal_gain_kw:
            return self
        cutoff = max([self.evaluated_day] + [n.day for n in usable])
        revised = replace(self, internal_gain_kw=level, evaluated_day=cutoff, holdout_mae_c=None)
        # This is an in-sample check, never a validation. Protect the colder
        # room until the next two unseen nights have tested the deployed fit.
        margin = .25
        if len(usable) >= 6:
            change = _night_score(usable, revised)['cold_risk_c'] - _night_score(usable, self)['cold_risk_c']
            margin = min(.25, max(0., change))
        return replace(revised, validation={'reason': 'Rebased legacy extra loss, awaiting later nights',
                       'previous_gain_kw': self.internal_gain_kw, 'airflow_nights': len(levels),
                       'provisional_margin_c': margin})

    def _bounded(self, train, fit, lag):
        old_loss, old_mass, gain = self.coefficients()
        loss = _toward(old_loss, fit[0], min(.005, old_loss * .05))
        mass = _toward(old_mass, fit[1], old_mass * .05)
        # Re-centre at the bounded slope and mass, using training nights only.
        level = median((loss*n.degree_hours + mass*n.change - n.reference_heat_kwh) / n.hours
                       for n in train)
        if self.evaluated_day:
            gain += (loss - old_loss) * median(n.degree_hours / n.hours for n in train)
            gain += (mass - old_mass) * median(n.change / n.hours for n in train)
            level = _toward(gain, level, .15)
        return HeatBalance(loss, mass, max(-1.5, min(2.5, level)), heating_lag_hours=lag)

    def learn(self, nights):
        """Freeze a bounded challenger before looking at two later, unused nights."""
        ordered = sorted({n.day: n for n in nights}.values(), key=lambda n: n.day)
        if len(ordered) < 3 or ordered[-1].day <= self.evaluated_day:
            return self
        day = ordered[-1].day
        known = [n for n in ordered if n.airflow_degree_hours is not None]
        inventory = [n for n in known if n.delivered_by_lag is not None]
        if self.heating_lag_hours != 1. or len(inventory) >= 8:
            known = inventory
        if len(known) < 8:
            # Bootstrap a background level only. Leave the seventh qualified
            # night untouched so it can form the first unseen pair.
            if len(known) == 7 or self.validation and self.validation.get('holdout_days'):
                return self
            seeded = self._bounded(known if len(known) >= 3 else ordered, self.coefficients(), 1.)
            # A few cold nights must not create another persistent extra load.
            if len(known) < 6 and seeded.internal_gain_kw < 0:
                seeded = replace(seeded, internal_gain_kw=max(seeded.internal_gain_kw,
                                                               min(0., self.internal_gain_kw)))
            return replace(seeded, evaluated_day=day,
                           validation={'reason': 'Waiting for eight airflow-qualified nights'})
        train, test = known[:-2], known[-2:]
        if test[0].day <= self.evaluated_day:
            return self
        previous = _night_score(test, self)
        check = {'trained_through': train[-1].day, 'training_nights': len(train),
                 'holdout_days': [n.day for n in test], 'previous': previous, 'accepted': False}
        lift = sorted(n.degree_hours / n.hours for n in train)
        enough_span = lift[-2] - lift[1] >= 3.
        candidates = []
        lags = LAGS if enough_span and all(n.delivered_by_lag is not None for n in known) else (self.heating_lag_hours,)
        for lag in lags:
            rows = [n.with_lag(lag) for n in train]
            fit = _fit(rows, *self.coefficients()[:2]) if enough_span else self.coefficients()
            if fit is None:
                continue
            trial = self._bounded(rows if enough_span else rows[-5:], fit, lag)
            training_error = _night_score(train, trial)['mae_c']
            candidates.append((training_error, abs(lag - self.heating_lag_hours), trial))
        selected = self
        fitted_loss = enough_span and bool(candidates)
        if not candidates:
            # A poorly identified slope must not freeze the background
            # indefinitely. Leave the physical parameters and lag alone.
            rows = [n.with_lag(self.heating_lag_hours) for n in train]
            candidate = self._bounded(rows, self.coefficients(), self.heating_lag_hours)
        else:
            candidate = min(candidates, key=lambda row: row[:2])[2]
        score = _night_score(test, candidate)
        check.update(challenger=score, challenger_parameters=candidate.parameters(),
                     heat_loss_span_sufficient=enough_span, fitted_loss=fitted_loss)
        if score['mae_c'] > .5 or score['worst_c'] > .6 or abs(score['bias_c']) > .25:
            check['reason'] = 'Later temperature error exceeds limits'
        elif score['mae_c'] >= previous['mae_c'] - 1e-6:
            check['reason'] = 'No improvement on later nights'
        elif score['cold_risk_c'] > previous['cold_risk_c'] + 1e-8:
            check['reason'] = 'Greater risk of overpredicting the colder room'
        else:
            selected = replace(candidate, validated_day=test[-1].day if fitted_loss else self.validated_day)
            check.update(accepted=True, reason='Accepted' if fitted_loss else 'Updated background only')
        check['deployed'] = _night_score(test, selected)
        return replace(selected, evaluated_day=test[-1].day,
                       holdout_mae_c=check['deployed']['mae_c'], validation=check)


def capacity_at(samples, outside, supply, flow, limit, mode=None):
    """Estimate typical sustained output from closely matched operating periods."""
    comparable = []
    for sample in samples:
        if mode is not None and sample.get('mode') != mode:
            continue
        if sample.get('hz') is not None and not .80 * limit <= sample['hz'] <= 1.20 * limit:
            continue
        distance = sqrt(((outside - sample['outside']) / 5.) ** 2
                        + ((supply - sample['supply']) / 8.) ** 2
                        + (((flow or sample['flow']) - sample['flow']) / 35.) ** 2
                        + ((limit - sample['limit']) / 18.) ** 2)
        if distance <= 1. and abs(outside - sample['outside']) <= 4.:
            comparable.append((distance, sample))
    neighbors = sorted(comparable, key=lambda pair: pair[0])[:12]
    if not neighbors:
        return None
    # Keep unusual long defrosts in history. Require repeat evidence before
    # allowing that behavior to define the normal output at this operating point.
    ordinary = [(distance, sample) for distance, sample in neighbors if sample['defrost_fraction'] <= .4]
    if len(neighbors) - len(ordinary) < 3:
        neighbors = ordinary
    if not neighbors:
        return None
    weighted = sorted((s['heat_kw'] * min(1., limit / s['limit']), exp(-2 * distance**2))
                      for distance, s in neighbors)
    cutoff = sum(weight for _, weight in weighted) / 2
    for heat, weight in weighted:
        cutoff -= weight
        if cutoff <= 0:
            break
    return {'heat_kw': heat,
            'defrost_minutes_per_hour': 60 * median(s['defrost_fraction'] for _, s in neighbors),
            'periods': len(neighbors), 'nearest_distance': neighbors[0][0]}


def planning_capacity(samples, outside, supply, flow, limit, active_kw, mode=None):
    """Use comparable cycles, with a defrost-inclusive reference for sparse data."""
    observed = capacity_at(samples, outside, supply, flow, limit, mode)
    if observed and observed['periods'] >= 3:
        return {**observed, 'source': 'Observed defrost cycles'}
    provisional = active_kw * SUSTAINED_COMPRESSOR_HEAT_KW / ACTIVE_COMPRESSOR_HEAT_KW
    return {'heat_kw': provisional * min(1., limit / SUSTAINED_REFERENCE_HZ),
            'defrost_minutes_per_hour': None, 'periods': observed['periods'] if observed else 0,
            'source': 'Provisional sustained output'}


class BuildingModel:
    def __init__(self, zone, options=None):
        self.zone = ZoneInfo(zone)
        options = options or {}
        self.heat_balance = HeatBalance(*(options.get(key, DEFAULTS[key])
                                         for key in ('heat_loss_kw_per_k', 'thermal_capacity_kwh_per_k')))
        self.nights = deque(maxlen=45)
        self.gain_windows = deque(maxlen=GAIN_DAYS * GAIN_BLOCKS)
        self.window = None
        self.capacity = deque(maxlen=96)
        self.space_heat = SpaceHeatHistory()
        self.frost = DefrostHistory()
        self.history_checked = False
        self.previous = None
        self.missing_since = None
        self.night = None
        self.cycle = None
        self.heat_by_lag = {}
        self.continuous_hours = 0.
        self.recent_capacity = None
        self.revision = 0

    def dump(self):
        return {'nights': [asdict(n) for n in self.nights], 'capacity': [asdict(c) for c in self.capacity],
                'gain_windows': [asdict(w) for w in self.gain_windows],
                'history_version': HISTORY_VERSION, 'history_checked': self.history_checked,
                'heat_balance': asdict(self.heat_balance), 'defrost': self.frost.dump(),
                'space_heat_runs': [asdict(r) for r in self.space_heat.runs]}

    def restore(self, data):
        if not data:
            return
        self.frost.restore(data.get('defrost') if isinstance(data, dict) else None)
        if isinstance(data, dict) and isinstance(data.get('gain_windows'), list):
            windows = {}
            for row in data['gain_windows'][-self.gain_windows.maxlen:]:
                try:
                    w = GainWindow(**row)
                    if w.valid():
                        windows[w.day, w.block] = replace(w, delivered=tuple(w.delivered))
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
            self.gain_windows.extend(windows[key] for key in sorted(windows))
        try:
            nights = []
            for row in data['nights']:
                night = Night(**row)
                if night.delivered_by_lag is not None:
                    values = tuple(night.delivered_by_lag)
                    if len(values) != len(LAGS) or not all(isfinite(q) and 0 <= q <= 8 * night.hours for q in values):
                        return
                    night = replace(night, delivered_by_lag=values)
                nights.append(night)
            nights = sorted({n.day: n for n in nights}.values(), key=lambda n: n.day)
            capacity = [Capacity(**row) for row in data['capacity']]
            if any(not all(isfinite(v) for k, v in asdict(row).items()
                           if v is not None and k != 'delivered_by_lag') for row in (*nights, *capacity)):
                return
            if (any(not (0 < n.day and 6. - 1e-6 <= n.hours <= 12. and 5 <= n.degree_hours / n.hours <= 65
                         and 0 <= n.heat_kwh <= 8 * n.hours and abs(n.change) <= 4
                         and abs(n.coldest_change) <= 4 and (n.airflow_degree_hours is None
                             or 50 <= n.airflow_degree_hours / n.degree_hours <= 500)) for n in nights)
                    or any(not (c.end >= 0 and .3 <= c.hours <= 3.01 and .15 <= c.heat_kw <= 8
                                and -45 <= c.outside <= 40 and 5 <= c.supply <= 90 and 50 <= c.flow <= 500
                                and 20 <= c.limit <= 150 and 0 <= c.defrost_fraction <= .7
                                and (c.mode is None or c.mode in range(5))
                                and (c.hz is None or 20 <= c.hz <= 150)
                                and (c.reported_limit is None or 20 <= c.reported_limit <= 150)
                                and (c.active_kw is None or c.active_kw > 0)) for c in capacity)):
                return
            self.nights.extend(nights[-self.nights.maxlen:])
            self.capacity.extend(capacity[-self.capacity.maxlen:])
            if isinstance(data.get('space_heat_runs'), list):
                self.space_heat.restore(data['space_heat_runs'][-self.space_heat.runs.maxlen:])
            self.history_checked = data.get('history_version') == HISTORY_VERSION and data.get('history_checked') is True
        except (KeyError, TypeError, ValueError):
            return
        try:
            fit = HeatBalance(**data['heat_balance'])
            if 'validation' not in data['heat_balance']:
                # The old score belonged to the unbounded proposal. Keep the
                # parameters and cutoff, and wait for new evidence.
                fit = replace(fit, validated_day=0, holdout_mae_c=None,
                              validation={'reason': 'Previous score retired, awaiting later nights'})
            if (.001 <= fit.heat_loss_kw_per_k <= 1. and 2 <= fit.thermal_capacity_kwh_per_k <= 100
                    and -1.5 <= fit.internal_gain_kw <= 2.5 and 0 <= fit.validated_day <= fit.evaluated_day
                    and isinstance(fit.evaluated_day, int) and isinstance(fit.validated_day, int)
                    and fit.heating_lag_hours in LAGS
                    and (fit.validation is None or isinstance(fit.validation, dict))
                    and (fit.holdout_mae_c is None or isfinite(fit.holdout_mae_c) and fit.holdout_mae_c >= 0)):
                self.heat_balance = fit if 'gain_windows' in data else fit.retire_legacy_loss(self.nights)
                return
        except (KeyError, TypeError, ValueError):
            pass
        self.heat_balance = self.heat_balance.learn(list(self.nights))

    def merge(self, history):
        nights = {n.day: n for n in history.nights}
        for n in self.nights:
            row = nights.get(n.day)
            if row is None or row.airflow_degree_hours is None or (
                    n.airflow_degree_hours is not None and n.delivered_by_lag is not None):
                nights[n.day] = n
        cycles = {round(c.end / 240): c for c in history.capacity}
        for c in self.capacity:
            key = round(c.end / 240)
            if c.hz is not None or key not in cycles:
                cycles[key] = c
        self.nights.clear()
        self.nights.extend(sorted(nights.values(), key=lambda n: n.day))
        windows = {(w.day, w.block): w for source in (history, self) for w in source.gain_windows}
        self.gain_windows.clear()
        self.gain_windows.extend(windows[key] for key in sorted(windows))
        self.capacity.clear()
        self.capacity.extend(sorted(cycles.values(), key=lambda c: c.end))
        self.space_heat.merge(history.space_heat)
        self.frost.merge(history.frost)
        self.heat_balance = self.heat_balance.learn(list(self.nights))
        self.history_checked = True
        self.revision += 1

    def observe(self, current, disturbed=False):
        if current is None or current.heat is None:
            self.space_heat.reset_windows()
            self.cycle = None
            if disturbed:
                self.night = None
                self.window = None
            if self.missing_since is None and self.previous is not None:
                self.missing_since = self.previous.time
            return
        gap = self.missing_since is not None
        if gap:
            if current.time - self.missing_since <= 600 and self.previous is not None:
                # Bounded linear integration across short dropouts. Do not
                # infer a complete defrost cycle across a missing status.
                self.cycle = None
            else:
                self.previous = None
                self._finish_night()
                self.cycle = None
            self.missing_since = None
        previous, self.previous = self.previous, current
        if previous is not None and previous.mode != current.mode:
            self.recent_capacity = None
        if current.heat >= .25 and current.frequency >= .75 * current.limit and not current.defrost:
            heat = current.heat * min(1.2, current.limit / current.frequency)
            self.recent_capacity = (current.time, heat)
        if previous is None or not 30 <= current.time - previous.time <= 600:
            self._finish_night()
            self.window = None
            self.cycle = None
            self.space_heat.reset_windows()
            self.continuous_hours = 0.
            self.heat_by_lag = dict.fromkeys(LAGS, current.heat)
            return

        hours = (current.time - previous.time) / 3600
        heat = (previous.heat + current.heat) / 2
        self.continuous_hours += hours
        old_heat = self.heat_by_lag
        self.heat_by_lag = {lag: filtered_heat(old_heat[lag], heat, hours, lag)[0] for lag in LAGS}

        if not gap:
            self._capacity(previous, current, hours)
            if self.space_heat.observe(previous, current):
                self.revision += 1
        self._balance(previous, current, hours, old_heat, disturbed)

    def _balance(self, previous, current, hours, old_heat, disturbed):
        local = datetime.fromtimestamp(current.time, self.zone)
        day = (local.date() - timedelta(days=local.hour < 12)).toordinal()
        if self.night is not None and (self.night['day'] != day or 7 <= local.hour < 22):
            self._finish_night()
        if self.continuous_hours < 1.:
            return
        if (disturbed or max(previous.inline, current.inline) > .05
                or max(abs(a - b) for a, b in zip(previous.rooms, current.rooms)) > .3
                or abs(previous.outside - current.outside) > 3):
            # The balance cannot bridge a large unobserved input or an inline run.
            self.night = None
            self.window = None
            return
        room = sum(current.rooms) / 2
        previous_room = sum(previous.rooms) / 2
        lift = (room + previous_room - current.outside - previous.outside) / 2
        if not 5 <= lift <= 65:
            self.night = None
            self.window = None
            return

        def integrate(row, date):
            if row is None:
                row = {'day': date, 'hours': 0., 'degree_hours': 0., 'heat_kwh': 0.,
                       'airflow_degree_hours': 0., 'start_room': previous_room,
                       'start_heat': old_heat, 'start_coldest': min(previous.rooms)}
            row['hours'] += hours
            row['degree_hours'] += lift * hours
            row['heat_kwh'] += (previous.heat + current.heat) / 2 * hours
            if previous.flow is None or current.flow is None:
                row['airflow_degree_hours'] = None
            elif row['airflow_degree_hours'] is not None:
                row['airflow_degree_hours'] += (previous.flow + current.flow) / 2 * lift * hours
            row['room'] = room
            row['coldest'] = min(current.rooms)
            row['end_heat'] = self.heat_by_lag
            return row

        if not 7 <= local.hour < 22:
            self.night = integrate(self.night, day)

        # Attribute the interval ending on a boundary to the previous block.
        # Never stretch a short day or squeeze a long DST day into four hours.
        start = datetime.fromtimestamp(previous.time, self.zone)
        date, block = start.date().toordinal(), start.hour // GAIN_BLOCK_HOURS
        if hours > 3 / 60 or previous.flow is None or current.flow is None:
            self.window = None
            return
        if self.window and (self.window['day'], self.window['block']) != (date, block):
            self.window = None
        self.window = integrate(self.window, date)
        self.window['block'] = block
        if (date, block) != (local.date().toordinal(), local.hour // GAIN_BLOCK_HOURS):
            row, self.window = self.window, None
            ventilation = AIR_HEAT * (row['airflow_degree_hours'] - REFERENCE_FLOW * row['degree_hours'])
            window = GainWindow(date, block, row['hours'], row['degree_hours'], ventilation,
                                room - row['start_room'], self._delivered(row))
            if window.valid() and (not self.gain_windows or
                    (date, block) > (self.gain_windows[-1].day, self.gain_windows[-1].block)):
                self.gain_windows.append(window)
                self.revision += 1

    @staticmethod
    def _delivered(row):
        return tuple(max(0., row['heat_kwh'] + lag * (row['start_heat'][lag] - row['end_heat'][lag]))
                     for lag in LAGS)

    def _finish_night(self):
        row, self.night = self.night, None
        if row is None or not 6. - 1e-6 <= row['hours'] <= 12.:
            return
        # Delivered energy = production plus the change in stored energy.
        # Keep the one-hour field for stores recorded before lag validation.
        delivered = self._delivered(row)
        night = Night(row['day'], row['hours'], row['degree_hours'], delivered[LAGS.index(1.)],
                      row['room'] - row['start_room'], row['coldest'] - row['start_coldest'],
                      row['airflow_degree_hours'], delivered)
        if ((not self.nights or self.nights[-1].day != night.day)
                and abs(night.change) <= 4 and abs(night.coldest_change) <= 4):
            self.nights.append(night)
            self.heat_balance = self.heat_balance.learn(list(self.nights))
            self.revision += 1

    def _capacity(self, previous, current, hours):
        if (current.time - previous.time > 180 or current.mode != previous.mode
                or any(r.dhw or r.inline > .05 or (r.flow is None and not r.defrost)
                       for r in (previous, current))):
            self.cycle = None
            return
        start = current.defrost and not previous.defrost
        cycle = self.cycle
        # A plateau without both boundaries belongs to the steady surface.
        # Integrate every interval, including ramp-up, at its earlier state.
        if cycle is not None:
            cycle['hours'] += hours
            for key in ('heat', 'outside', 'supply', 'defrost'):
                cycle[key] += hours * getattr(previous, key)
            cycle['demand'] += hours * (previous.demand or previous.defrost)
            if not previous.defrost and previous.frequency >= 20 and previous.heat > 0:
                cycle['active'] += hours
                cycle['at_capacity'] += hours * (previous.frequency >= .85 * previous.limit)
                for key in ('flow', 'frequency', 'limit'):
                    cycle[key] += hours * getattr(previous, key)
                cycle['reported'] += hours * (previous.reported_limit or previous.limit)
            if cycle['hours'] > 3.01:
                self.cycle = None
            elif start:
                self._finish_cycle(current.time, current.mode)
        if start:
            self.cycle = dict.fromkeys(('hours', 'heat', 'outside', 'supply', 'defrost', 'demand',
                                        'active', 'at_capacity', 'flow', 'frequency', 'limit', 'reported'), 0.)

    def _finish_cycle(self, end, mode):
        cycle = self.cycle
        hours, active = cycle['hours'], cycle['active']
        if (hours < .3 or not active or cycle['at_capacity'] < .60 * (hours - cycle['defrost'])
                or cycle['demand'] < .75 * hours):
            return
        heat = cycle['heat'] / hours
        defrost = cycle['defrost'] / hours
        if .15 <= heat <= 8 and defrost <= .7:
            self.capacity.append(Capacity(end, hours, heat, cycle['outside'] / hours, cycle['supply'] / hours,
                                          cycle['flow'] / active, cycle['limit'] / active, defrost,
                                          cycle['frequency'] / active, cycle['heat'] / active,
                                          mode, cycle['reported'] / active))
            self.revision += 1

    def background(self, now, feedback):
        """Learn residual gains separately from the slower reference heat loss.

        Recompute from the original observations whenever the baseline changes.
        Feedback estimates the same absolute level, so subtract the correction
        already explained by the energy balance before applying either signal.
        """
        local = datetime.fromtimestamp(now, self.zone)
        today = local.date().toordinal()
        fit = self.heat_balance
        blocks = [[] for _ in range(GAIN_BLOCKS)]
        for w in self.gain_windows:
            if (0 <= today - w.day < GAIN_DAYS and
                    (w.day < today or w.block < local.hour // GAIN_BLOCK_HOURS)):
                blocks[w.block].append(w.residual_kw(fit))
        # Limit the change to at most 0.3 K per block even for a light house.
        limit = min(.65, .3 * fit.thermal_capacity_kwh_per_k / GAIN_BLOCK_HOURS)
        result = []
        for block, samples in enumerate(blocks):
            correction = 0.
            if len(samples) >= 3:
                # Require repeated evidence on separate days. Test the shrunk
                # estimate on later days that did not contribute to the median.
                count = 2 if len(samples) >= 6 else 1
                train, check = samples[:-count], samples[-count:]
                level = median(train)
                stable = sum(x * level > 0 for x in train) * 3 >= 2 * len(train)
                proposed = _toward(0., level * len(train) / (len(train) + 2), limit)
                if stable and sum(abs(x-proposed) for x in check) < sum(map(abs, check)):
                    correction = proposed
            recent = feedback.get(block, [])
            adjustment = 0.
            if len(recent) >= 3:
                differences = [x - fit.internal_gain_kw - correction for x in recent]
                delta = median(differences)
                if sum(x * delta > 0 for x in differences) * 3 >= 2 * len(differences):
                    adjustment = _toward(0., .25 * delta, .12)
            net = _toward(0., correction + adjustment, limit)
            result.append({'from_hour': block * GAIN_BLOCK_HOURS, 'days': len(samples),
                           'balance_adjustment_kw': correction, 'matched_hours': len(recent),
                           'forecast_adjustment_kw': net - correction,
                           'gain_kw': fit.internal_gain_kw + net})
        return result

    def estimate(self, now):
        nights = list(self.nights)
        fit = self.heat_balance
        capacities = [asdict(c) for c in self.capacity if 0 <= now - c.end <= 21 * 86400]
        result = {'nights': len(nights), 'capacity_periods': len(capacities),
                  'capacity_samples': capacities, 'space_heat_runs': tuple(self.space_heat.runs),
                  'validated': bool(fit.validated_day),
                  **asdict(fit), 'reference_airflow_m3h': REFERENCE_FLOW,
                  'effective_heat_loss_kw_per_k': fit.heat_loss_kw_per_k,
                  'recent_balance_error_c': fit.holdout_mae_c,
                  'airflow_nights': sum(n.airflow_degree_hours is not None for n in nights),
                  'stored_heat_kw': self.heat_by_lag.get(fit.heating_lag_hours)
                  if self.continuous_hours >= 1. and self.missing_since is None else None,
                  'source': 'Airflow and sensible heat plus compressor power estimate'}
        if self.recent_capacity and 0 <= now - self.recent_capacity[0] <= 7200:
            result['recent_heating_kw'] = self.recent_capacity[1]
        return result


def replay(recorded, start, end, zone):
    model = BuildingModel(zone)
    events = sorted(((max(start, state.last_updated.timestamp()), entity, state)
                     for entity, states in recorded.items() for state in states), key=lambda row: row[0])
    snapshot = {}
    index = 0
    updated = None
    air_limit = AirLimit()
    room_history = deque()
    for now in range(int(start) + 60, int(end) + 1, 60):
        while index < len(events) and events[index][0] <= now:
            timestamp, entity, state = events[index]
            snapshot[entity] = state
            if entity in HEARTBEAT:
                updated = timestamp
            index += 1
        # Recorder emits changes rather than every poll. Require a heat-pump
        # heartbeat; a long gap ends both the heat balance and the cycle.
        if updated is None or now - updated > 360:
            room_history.clear()
            model.observe(None)
            continue
        reported = datetime.fromtimestamp(now, timezone.utc)
        states = snapshot_at(snapshot, reported)
        model.frost.observe(states, now, historical=True)
        sample = reading(states, now, air_limit=air_limit)
        air_limit.update(states, now)
        if sample is None:
            room_history.clear()
        while room_history and now - room_history[0][0] > 1800:
            room_history.popleft()
        disturbed = bool(sample and room_history and any(
            room - earlier > .55 for room, earlier in zip(sample.rooms, room_history[0][1])))
        if sample:
            room_history.append((now, sample.rooms))
        model.observe(sample, disturbed)
    model._finish_night()
    return model


async def backfill(hass, end, zone):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.history import get_significant_states

    start = end - 9 * 86400
    recorder = get_instance(hass)
    recorded = await recorder.async_add_executor_job(partial(get_significant_states, hass,
        datetime.fromtimestamp(start, timezone.utc), datetime.fromtimestamp(end, timezone.utc),
        entity_ids=list(IDS), include_start_time_state=True, significant_changes_only=False,
        minimal_response=False, no_attributes=False))
    return await hass.async_add_executor_job(replay, recorded, start, end, zone)
