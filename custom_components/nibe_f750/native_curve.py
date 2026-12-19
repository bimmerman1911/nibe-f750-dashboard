"""One C1 heating curve for native and price-aware control."""
from collections import defaultdict
from dataclasses import dataclass
from operator import itemgetter
from statistics import median

from .engine import C1, REQUIRED, fresh, number

CURVE_NUMBER = 'sensor.vp_heating_curve'
OUTDOOR = 'sensor.vp_current_outd_temp_bt1'
DEFAULT_OFFSET = 0.
MIN_SUPPLY = 20.
MAX_SUPPLY = 60.


def curve_reading(states, now):
    """Use the raw outdoor value and calculated C1 supply, never room error."""
    def read(entity):
        state = states.get(entity)
        return number(state.state) if fresh(state, now) else None
    outside, offset, target = (read(entity) for entity in (OUTDOOR, C1, REQUIRED))
    if None in (outside, offset, target) or not (-55 <= outside <= 50 and -10 <= offset <= 10 and 5 <= target <= 80):
        return None
    return now, outside, offset, target, read(CURVE_NUMBER)


@dataclass(frozen=True, slots=True)
class HeatingCurve:
    offset: float
    supply_at_zero: float
    slope: float
    offset_gain: float
    observations: int
    curve_number: float | None
    fitted_weather: bool

    def base(self, outside):
        """Unclipped zero-offset temperature, also used to invert the curve."""
        return self.supply_at_zero - self.slope * outside

    def target(self, outside, offset=None):
        level = self.offset if offset is None else offset
        return max(MIN_SUPPLY, min(MAX_SUPPLY, self.base(outside) + self.offset_gain * level))


def planning_curve(response, sample):
    """Rebuild the frozen calibration, or anchor the prior to today's C1 reading."""
    if 'curve' in response:
        return HeatingCurve(**response['curve'])
    anchor = (sample['time'], sample['outside'], sample['offset'], sample['required'], None)
    return fit_curve((), anchor, gain=response.get('offset_gain', 2.5))


def fit_curve(samples, anchor, offset=DEFAULT_OFFSET, gain=2.5):
    """Estimate the local shape of the configured curve from native targets.

    Compare stable offsets at nearly the same outdoor temperature first.
    Then remove that offset effect to estimate the weather slope and level.
    Saturated target readings do not describe the unconstrained curve.
    """
    _, outside, applied, target, curve_number = anchor
    recent = sorted(samples, key=itemgetter(0))[-672:]
    observed = [row for row in recent if MIN_SUPPLY < row[3] < MAX_SUPPLY
                and (curve_number is None or row[4] in (None, curve_number))]
    by_weather = defaultdict(lambda: defaultdict(list))
    for _, temperature, commanded, supply, _ in observed:
        by_weather[round(temperature * 2) / 2][commanded].append(supply)
    gains, wide_gains = [], []
    for group in by_weather.values():
        targets = sorted((commanded, median(values)) for commanded, values in group.items())
        for i, (a, value_a) in enumerate(targets):
            for b, value_b in targets[i + 1:]:
                if b - a >= 2:
                    estimate = (value_b - value_a) / (b - a)
                    if .7 <= estimate <= 3.5:
                        gains.append(estimate)
                        # A large offset step with repeated, settled targets
                        # gives useful leverage even on a flat-weather night.
                        if b - a >= 4 and min(len(group[a]), len(group[b])) >= 2:
                            wide_gains.append(estimate)
    if len(gains) >= 3:
        gain = median(gains)
    elif wide_gains:
        gain = median(wide_gains)

    weather_points = sorted((temperature, median(median(supplies) - gain * commanded
                                                for commanded, supplies in group.items()))
                            for temperature, group in by_weather.items())
    slopes = []
    for i, (a, value_a) in enumerate(weather_points):
        for b, value_b in weather_points[i + 1:]:
            if b - a >= 2:
                estimate = (value_a - value_b) / (b - a)
                if .2 <= estimate <= 2.:
                    slopes.append(estimate)
    slope = median(slopes) if len(slopes) >= 3 else .65
    if len(gains) < 3 and not wide_gains and MIN_SUPPLY < target < MAX_SUPPLY:
        # Until the gain is identifiable, mixing very different offsets can
        # predict a false compressor stop even with an unchanged C1 setting.
        base = target - gain * applied + slope * outside
    elif weather_points:
        nearby = [point for point in weather_points if abs(point[0] - outside) <= 8] or weather_points
        base = median(value + slope * temperature for temperature, value in nearby)
    else:
        base = target - gain * applied + slope * outside
    return HeatingCurve(offset, base, slope, gain, len(observed), curve_number, len(slopes) >= 3)
