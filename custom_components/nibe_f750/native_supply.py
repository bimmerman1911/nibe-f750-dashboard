"""Measured BT61 response for the fixed-curve Default simulation."""
from dataclasses import dataclass
from math import expm1
from statistics import median

from .engine import C1, PRIORITY, ROOM1, ROOM2, SUPPLY, fresh, number

FREQUENCY = 'sensor.vp_current_compressor_frequency'
INLINE = 'sensor.vp_power_internal_add_heat'
STATUSES = ('sensor.vp_status', 'sensor.vp_status_compressor')
WINDOW_SECONDS = 600.


class SupplyHistory:
    def __init__(self):
        self.windows = {}
        self.first = self.previous = None
        self.hz_seconds = 0.

    def observe(self, states, now):
        sample = supply_sample(states, now)
        previous = self.previous
        self.previous = sample
        if (sample is None or previous is None or sample[4] != previous[4]
                or not 0 < now - previous[0] <= 180):
            self.first = sample
            self.hz_seconds = 0.
            return
        self.hz_seconds += (previous[3] + sample[3]) / 2. * (now - previous[0])
        start, room, supply, _, _ = self.first
        duration = now - start
        if duration >= WINDOW_SECONDS:
            self.windows[str(int(now // WINDOW_SECONDS))] = (
                now, duration / 3600., room, supply, sample[2], self.hz_seconds / duration)
            self.first = sample
            self.hz_seconds = 0.


def supply_sample(states, now):
    """Use steady settings, with no resistance heat or active defrost."""
    priority = states.get(PRIORITY)
    if not fresh(priority, now) or priority.state not in ('Heating', 'Hot water', 'Off'):
        return None
    if any('defrost' in states[e].state.lower() for e in STATUSES if e in states):
        return None
    values = [number(states[e].state) if fresh(states.get(e), now) else None
              for e in (ROOM1, ROOM2, SUPPLY, FREQUENCY, INLINE, C1)]
    if None in values:
        return None
    room1, room2, supply, hz, inline, offset = values
    heating = priority.state == 'Heating'
    if (not (5 <= room1 <= 35 and 5 <= room2 <= 35 and 15 <= supply <= 80 and 0 <= inline <= .05)
            or heating and not 20 <= hz <= 150):
        return None
    return now, (room1 + room2) / 2., supply, hz if heating else 0., (priority.state, offset)


@dataclass(frozen=True, slots=True)
class SupplyResponse:
    degrees_per_hz: float | None = None
    heating_hours: float | None = None
    cooling_hours: float | None = None
    heating_windows: int = 0
    cooling_windows: int = 0


def fit_supply_response(windows):
    """Fit the water loop's approach to equilibrium during heating and cooling."""
    heating, cooling = [], []
    for _, hours, room, before, after, hz in windows:
        if hz:
            heating.append((hours, before - room, after - before, hz))
        elif before >= room + 3.:
            cooling.append((hours, before - room, after - before))

    gain = warm = cold = None
    if len(heating) >= 8 and max(r[3] for r in heating) - min(r[3] for r in heating) >= 15.:
        best = float('inf')
        for lag in (.35, .5, .75, 1., 1.25, 1.5, 1.75, 2., 2.5, 3.):
            rows = [(-expm1(-hours / lag), lift, rise, hz) for hours, lift, rise, hz in heating]
            coefficient = median((lift + rise / alpha) / hz for alpha, lift, rise, hz in rows)
            if .06 <= coefficient <= .34:
                error = sum(abs(alpha * (coefficient * hz - lift) - rise) for alpha, lift, rise, hz in rows)
                if error < best:
                    best, gain, warm = error, coefficient, lag
    if len(cooling) >= 5:
        cold = min((.5, .75, 1., 1.5, 2., 2.5, 3., 4., 5.),
                   key=lambda lag: sum(abs(lift * expm1(-hours / lag) - rise)
                                       for hours, lift, rise in cooling))
    return SupplyResponse(gain, warm, cold, len(heating), len(cooling))
