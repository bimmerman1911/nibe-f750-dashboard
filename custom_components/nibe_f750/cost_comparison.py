"""Price the same useful heat at the fixed-curve controller's unit costs.

The two policies start with the same stored energy. Weather, background gains
and hot-water draws cancel in their *difference*. Integrate only the effect
of heat production and changes in ventilation, never the gap between a live
room reading and a simulation that has been drifting since midnight.
"""
from dataclasses import asdict, dataclass
from math import exp, expm1, isfinite

from .airflow import PRESETS
from .building import AIR_HEAT


def _decay(rate, remaining, hours):
    """Mean fraction remaining at midnight for a constant input over a slice."""
    x = rate * hours
    return exp(-rate * remaining) * (-expm1(-x) / x if x else 1.)


def retained(rate, lag, remaining, hours):
    """Building plus heat still in transit, per unit of compressor output.

    The first-order emitter lag feeds a building losing heat at H/C. The
    response to an impulse of age t is (exp(-Ht/C) - k exp(-t/lag))/(1-k),
    where k = lag H/C. Average it over the actual interval, including DST days.
    """
    direct = _decay(rate, remaining, hours)
    k = rate * lag
    if not k:
        return direct
    if abs(1. - k) < 1e-6:
        # Equal time constants give (1+rate*t)*exp(-rate*t).
        def primitive(t):
            return -(2. + rate*t) * exp(-rate*t)
        return (primitive(remaining + hours) - primitive(remaining)) / (hours * rate)
    return (direct - k * _decay(1. / lag, remaining, hours)) / (1. - k)


@dataclass
class Load:
    kwh: float = 0.
    sek: float = 0.
    compressor: float = 0.
    inline: float = 0.
    supported: float = 0.
    heat: float = 0.

    def add(self, compressor, inline, price, retention, cop=None, support=0.):
        """Inputs in kWh. Only energy used for matching is discounted."""
        self.kwh += compressor + inline
        self.sek += (compressor + inline) * price
        self.compressor += compressor * retention
        self.inline += inline * retention
        if cop is not None and 1. <= cop <= 8.:
            evidence = compressor * retention * min(1., max(0., support))
            self.supported += evidence
            self.heat += evidence * cop


class Day:
    def __init__(self, end, rates):
        self.end = end
        self.rates = rates
        self.space = Load()
        self.water = Load()
        self.ventilation = 0.
        self.unclassified = 0.

    def add(self, a, b, price, space, water, space_aux, water_aux, cop, support, ventilation):
        hours = (b-a) / 3600.
        left = (self.end-b) / 3600.
        rate = self.rates['space_loss_rate']
        if space or space_aux:
            keep = retained(rate, self.rates['lag_hours'], left, hours)
            self.space.add(space, space_aux, price, keep, cop, support)
        if water or water_aux:
            self.water.add(water, water_aux, price, _decay(self.rates['water_loss_rate'], left, hours))
        # Extra ventilation loses room heat immediately, before the emitter lag.
        self.ventilation += ventilation * hours * _decay(rate, left, hours)

    def plan(self, steps, start):
        cursor = start
        for row in steps:
            a, b = max(cursor, row['start']), min(self.end, row['end'])
            if b <= a:
                continue
            cursor = b
            hours = (b-a) / 3600.
            share = (b-a) / (row['end']-row['start'])
            electric = row['compressor_kw'] * hours
            aux = row['inline_kw'] * hours
            if 'space_electric_kwh' not in row:
                self.unclassified += electric + aux
                continue
            space = min(electric, row['space_electric_kwh'] * share)
            water_aux = min(aux, row.get('dhw_inline_kwh', 0.) * share)
            evidence = row.get('cycle_electric_kwh', 0.)
            cop = row['cycle_heat_kwh'] / evidence if evidence else None
            support = evidence * share / space if space else 0.
            extra_flow = row.get('ventilation_airflow_m3h', PRESETS[0][1]) - PRESETS[0][1]
            vent = AIR_HEAT * extra_flow * (row['room'] - row['outdoor']) if extra_flow else 0.
            self.add(a, b, row['price'], space, electric-space, aux-water_aux, water_aux,
                     cop, support, vent)

    def recorded(self, rows, start, cutoff):
        for a, b, kw, price, *detail in rows:
            a, b = max(start, a), min(cutoff, b)
            if a >= b:
                continue
            hours = (b-a) / 3600.
            if not detail or detail[0] is None:
                self.unclassified += kw * hours
                continue
            water, inline, cop, ventilation = detail
            aux = min(kw, inline) * hours
            compressor = kw * hours - aux
            self.add(a, b, price, 0. if water else compressor, compressor if water else 0.,
                     0. if water else aux, aux if water else 0., cop, 1., ventilation)


def native_profile(steps, model, start, end):
    """Freeze the actual timing, efficiencies and inline share of the native replay."""
    rates = {
        'space_loss_rate': max(.001, model['heat_loss_kw_per_k'] + steps[0].get('ventilation_loss_delta', 0.))
                           / model['thermal_capacity_kwh_per_k'],
        'lag_hours': model.get('heating_lag_hours', 1.),
        'water_loss_rate': .0015 / model['tank_capacity_kwh_per_k'],
    }
    day = Day(end, rates)
    day.plan(steps, start)
    return {'rates': rates, 'space': asdict(day.space), 'water': asdict(day.water)}


def _match(smart, native, shared_cop, extra_loss=0.):
    """Return Default electricity at equal retained heat for one service.

    Use a common COP where either policy lacks evidence. Supported differences
    are weighted by the share of compressor energy with evidence on both sides.
    Inline electricity delivers one unit of heat per unit of electricity.
    """
    if native.kwh < 1e-8:
        # No observed native price for this service. Credit neither policy.
        return {'kwh': smart.kwh, 'sek': smart.sek, 'timing_sek': 0., 'basis': 'unchanged'}
    paired = 0.
    if smart.supported and native.supported:
        paired = min(smart.supported / smart.compressor, native.supported / native.compressor)
    def heat(load):
        cop = shared_cop
        if paired:
            cop += paired * (load.heat / load.supported - shared_cop)
        return load.compressor * cop + load.inline
    target = max(0., heat(smart) + extra_loss)
    unit = heat(native) / native.kwh
    equivalent = target / unit
    return {'kwh': equivalent, 'sek': equivalent * (native.sek / native.kwh),
            'smart_supported_cop': smart.heat / smart.supported if smart.supported else None,
            'native_supported_cop': native.heat / native.supported if native.supported else None,
            'timing_sek': smart.kwh * (native.sek / native.kwh) - smart.sek,
            'retained_heat_kwh': target, 'native_heat_per_kwh': unit,
            'paired_cop_support': paired, 'basis': 'matched heat'}


def compare(reference, steps, observations, start, cutoff, end, smart_kwh, smart_sek):
    """Compare complete days only. Never change the actual Smart Control bill."""
    profile = reference.get('profile')
    raw_kwh = reference.get('kwh')
    if not raw_kwh or raw_kwh < 1e-8:
        return None
    rate = reference['sek'] / raw_kwh
    timing = smart_kwh * rate
    result = {'basis': 'timing only', 'kwh': smart_kwh, 'sek': timing, 'timing_sek': timing - smart_sek}
    if profile:
        smart = Day(end, profile['rates'])
        smart.recorded(observations, start, cutoff)
        smart.plan(steps, cutoff)
        if smart.unclassified < 1e-6 and abs(smart.space.kwh + smart.water.kwh - smart_kwh) < 1e-5:
            rates = reference['recovery']
            space = _match(smart.space, Load(**profile['space']), rates['space_cop'], -smart.ventilation)
            water = _match(smart.water, Load(**profile['water']), rates['tank_cop'])
            result = {'basis': 'matched heat', 'space': space, 'water': water,
                      'timing_sek': space['timing_sek'] + water['timing_sek'],
                      'smart_space_kwh': smart.space.kwh, 'smart_water_kwh': smart.water.kwh,
                      'ventilation_loss_difference_kwh': smart.ventilation,
                      'kwh': space['kwh'] + water['kwh'], 'sek': space['sek'] + water['sek']}
    if not all(isfinite(result[key]) for key in ('sek', 'kwh')):
        return None
    result['heat_matching_sek'] = result['sek'] - smart_sek - result['timing_sek']
    return result
