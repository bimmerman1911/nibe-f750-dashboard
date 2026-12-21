"""Compare equivalent heat using the replay's electricity, heat and reserve rates.

The two policies start with the same stored energy. Weather, background gains
and hot-water draws cancel in their *difference*. Integrate only the effect
of heat production and changes in ventilation, never the gap between a live
room reading and a simulation that has been drifting since midnight.
"""
from dataclasses import asdict, dataclass
from math import exp, expm1, isfinite

from .airflow import PRESETS
from .building import AIR_HEAT
from .economics import recovery_kwh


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
    """One service. Inline heat is counted exactly once at COP 1."""
    kwh: float = 0.
    sek: float = 0.
    compressor_kwh: float = 0.
    heat_kwh: float = 0.
    inline_kwh: float = 0.
    unknown_electric_kwh: float = 0.
    retained_kwh: float = 0.
    unknown_kwh: float = 0.

    def add(self, compressor, inline, price, retention, heat):
        self.kwh += compressor + inline
        self.sek += (compressor + inline) * price
        self.inline_kwh += inline
        self.retained_kwh += inline * retention
        if heat is None:
            self.unknown_electric_kwh += compressor
            self.unknown_kwh += compressor * retention
        else:
            self.compressor_kwh += compressor
            self.heat_kwh += heat
            self.retained_kwh += heat * retention


class Day:
    def __init__(self, end, rates):
        self.end = end
        self.rates = rates
        self.space = Load()
        self.water = Load()
        self.ventilation = 0.
        self.unclassified = 0.

    def add(self, a, b, price, space, water, space_aux, water_aux, space_heat, water_heat, ventilation):
        hours = (b-a) / 3600.
        left = (self.end-b) / 3600.
        rate = self.rates['space_loss_rate']
        if space or space_aux:
            keep = retained(rate, self.rates['lag_hours'], left, hours)
            self.space.add(space, space_aux, price, keep, space_heat)
        if water or water_aux:
            self.water.add(water, water_aux, price, _decay(self.rates['water_loss_rate'], left, hours), water_heat)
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
            # The replay already blended learned COP, duty, defrost and modulation.
            # The cycle-only diagnostics are a subset, never a second COP model.
            space_heat = row['space_heat_kwh'] * share if 'space_heat_kwh' in row else None
            water_heat = row['dhw_heat_kwh'] * share if 'dhw_heat_kwh' in row else None
            extra_flow = row.get('ventilation_airflow_m3h', PRESETS[0][1]) - PRESETS[0][1]
            vent = AIR_HEAT * extra_flow * (row['room'] + row.get('ventilation_inlet_offset', 0.)
                                            - row['outdoor']) if extra_flow else 0.
            self.add(a, b, row['price'], space, electric-space, aux-water_aux, water_aux,
                     space_heat, water_heat, vent)

    def recorded(self, rows, start, cutoff):
        for a, b, kw, price, *detail in rows:
            a, b = max(start, a), min(cutoff, b)
            if a >= b:
                continue
            hours = (b-a) / 3600.
            if not detail:
                self.unclassified += kw * hours
                continue
            water, inline, cop, ventilation = detail[:4]
            if water is None and kw > 0.:
                self.unclassified += kw * hours
                continue
            aux = min(kw, inline) * hours
            compressor = kw * hours - aux
            heat = compressor * cop if cop is not None and 1. <= cop <= 8. else None
            self.add(a, b, price, 0. if water else compressor, compressor if water else 0.,
                     0. if water else aux, aux if water else 0., heat, None, ventilation)


def native_profile(steps, model, start, end):
    """Freeze the heat and electricity of the actual fixed-curve replay."""
    rates = {
        'space_loss_rate': max(.001, model['heat_loss_kw_per_k'] + steps[0].get('ventilation_loss_delta', 0.))
                           / model['thermal_capacity_kwh_per_k'],
        'lag_hours': model.get('heating_lag_hours', 1.),
        'water_loss_rate': .0015 / model['tank_capacity_kwh_per_k'],
    }
    day = Day(end, rates)
    day.plan(steps, start)
    return {'rates': rates, 'space': asdict(day.space), 'water': asdict(day.water),
            'ventilation': day.ventilation, 'unclassified': day.unclassified}


def _settle(smart, native, rates, *, water=False, ventilation=0.):
    """Compare equal production, then price only the resulting reserve difference."""
    fallback = rates['tank_cop' if water else 'space_cop']
    # Unmetered past heat uses the same service's simulated conversion rate.
    # This never changes the recorded electricity or the planned heat.
    cop = native.heat_kwh / native.compressor_kwh if native.compressor_kwh > 1e-8 else fallback
    def output(load):
        return load.heat_kwh + load.inline_kwh + load.unknown_electric_kwh * cop
    native_heat = output(native)
    if native_heat < 1e-8 or native.kwh < 1e-8:
        # No fixed-curve price for this service. Do not invent a saving or
        # assign the service to a different tariff.
        return {'kwh': smart.kwh, 'sek': smart.sek, 'timing_sek': 0., 'basis': 'unchanged',
                'raw_kwh': native.kwh, 'raw_sek': native.sek, 'reserve_kwh': 0., 'reserve_sek': 0.}
    scale = output(smart) / native_heat
    difference = (smart.retained_kwh + smart.unknown_kwh * cop
                  - scale * (native.retained_kwh + native.unknown_kwh * cop) - ventilation)
    adjustment = recovery_kwh(0. if water else difference, difference if water else 0.,
                               rates['space_cop'], rates['tank_cop'])
    # A surplus cannot displace more than this service consumed.
    adjustment = max(-native.kwh * scale, adjustment)
    value = adjustment * rates['price']
    timing = smart.kwh * native.sek / native.kwh - smart.sek
    return {'kwh': native.kwh * scale + adjustment, 'sek': native.sek * scale + value,
            'basis': 'matched heat', 'production_ratio': scale,
            'raw_kwh': native.kwh, 'raw_sek': native.sek, 'timing_sek': timing,
            'retained_difference_kwh': difference, 'reserve_kwh': adjustment, 'reserve_sek': value,
            'smart_cop': smart.heat_kwh / smart.compressor_kwh if smart.compressor_kwh > 1e-8 else None,
            'native_cop': native.heat_kwh / native.compressor_kwh if native.compressor_kwh > 1e-8 else None,
            'fallback_cop': cop if smart.unknown_kwh > 1e-8 else None}


def compare(reference, steps, observations, start, cutoff, end, smart_kwh, smart_sek, fan):
    """Compare complete days only. Never change the actual Smart Control bill."""
    profile = reference.get('profile')
    raw_kwh = reference.get('kwh')
    if raw_kwh is None:
        return None
    fan_kwh, fan_sek = reference.get('fan_kwh', 0.), reference.get('fan_sek', 0.)
    smart_pump = smart_kwh - fan['kwh']
    fan_delta = fan_sek - fan['sek']
    result = None
    if profile and 'retained_kwh' in profile['space'] and not profile['unclassified']:
        smart = Day(end, profile['rates'])
        smart.recorded(observations, start, cutoff)
        smart.plan(steps, cutoff)
        if smart.unclassified < 1e-6 and abs(smart.space.kwh + smart.water.kwh - smart_pump) < 1e-5:
            rates = reference['recovery']
            vent = smart.ventilation - profile['ventilation']
            space = _settle(smart.space, Load(**profile['space']), rates, ventilation=vent)
            water = _settle(smart.water, Load(**profile['water']), rates, water=True)
            reserve = space['reserve_sek'] + water['reserve_sek']
            volume = space['sek'] + water['sek'] - reserve - (reference['sek'] - fan_sek)
            result = {'basis': 'matched heat', 'space': space, 'water': water,
                      'timing_sek': space['timing_sek'] + water['timing_sek'],
                      'smart_space_kwh': smart.space.kwh, 'smart_water_kwh': smart.water.kwh,
                      'ventilation_loss_difference_kwh': vent, 'reserve_sek': reserve,
                      'reserve_price': rates['price'], 'volume_sek': volume,
                      'kwh': space['kwh'] + water['kwh'] + fan_kwh,
                      'sek': space['sek'] + water['sek'] + fan_sek}
    if result is None:
        # Legacy unclassified consumption can only support a timing comparison.
        # Keep fan electricity on its own schedule even in this fallback.
        if raw_kwh - fan_kwh < 1e-8:
            return None
        timing = smart_pump * (reference['sek'] - fan_sek) / (raw_kwh - fan_kwh)
        result = {'basis': 'timing only', 'kwh': smart_pump + fan_kwh, 'sek': timing + fan_sek,
                  'timing_sek': timing - (smart_sek - fan['sek'])}
    if not all(isfinite(result[key]) for key in ('sek', 'kwh')):
        return None
    result.update(fan_sek=fan_sek, fan_kwh=fan_kwh, fan_difference_sek=fan_delta)
    result['heat_matching_sek'] = result['sek'] - smart_sek - result['timing_sek'] - fan_delta
    return result
