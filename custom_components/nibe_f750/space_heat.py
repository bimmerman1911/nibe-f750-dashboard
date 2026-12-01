"""Observed sensible space heat and compressor electricity over complete runs."""
from collections import deque
from dataclasses import asdict, dataclass
from math import isfinite, sqrt
from statistics import median

HZ_STEP = 10
BT12_STEP = 5
HZ_GRID = range(20, 151, HZ_STEP)
BT12_GRID = range(20, 76, BT12_STEP)


def compressor_kw(hz, bt12):
    return max(0., hz * (.0161 + .000208 * (bt12 - 45)))


@dataclass(frozen=True)
class Run:
    end: float
    hours: float
    hz: float
    flow: float
    inlet: float
    bt12: float
    evaporator: float | None
    heat_kwh: float
    electric_kwh: float
    defrost_hours: float


class SpaceHeatHistory:
    def __init__(self):
        self.runs = deque(maxlen=400)
        self.window = None

    def restore(self, rows):
        for row in rows:
            try:
                run = Run(**row)
                if (all(isfinite(v) for v in asdict(run).values() if v is not None)
                        and 0 < run.end and .3 <= run.hours <= 3.01 and 20 <= run.hz <= 150
                        and 50 <= run.flow <= 500 and 5 <= run.inlet <= 40 and 10 <= run.bt12 <= 80
                        and 0 < run.electric_kwh <= 4.*run.hours
                        and 1. <= run.heat_kwh / run.electric_kwh <= 8.
                        and 0 <= run.defrost_hours < run.hours):
                    self.runs.append(run)
            except (TypeError, ValueError):
                continue

    def merge(self, history):
        unique = {round(run.end / 300): run for run in (*history.runs, *self.runs)}
        self.runs.clear()
        self.runs.extend(sorted(unique.values(), key=lambda run: run.end))

    def observe(self, previous, current):
        """Close at a defrost or stop, or keep a long steady period without either."""
        def operating(sample):
            return sample.frequency >= 20 and not sample.defrost and sample.heat > 0

        if (previous is None or not 0 < current.time - previous.time <= 180
                or previous.dhw or previous.inline > .05 or previous.electric_kw is None):
            self.window = None
            return False
        excluded = current.dhw or current.inline > .05
        if current.electric_kw is None and not excluded:
            self.window = None
            return False
        was_on = operating(previous)
        on = not excluded and operating(current)
        starts = not excluded and current.defrost and not previous.defrost
        restarts = on and not (was_on or previous.defrost)
        saved = False
        window = self.window
        if window is not None:
            hours = (current.time - previous.time) / 3600.
            window['hours'] += hours
            window['heat'] += hours * previous.heat
            window['electric'] += hours * previous.electric_kw
            window['defrost'] += hours * previous.defrost
            if was_on:
                window['active'] += hours
                window['hz2'] += hours * previous.frequency ** 2
                for key in ('frequency', 'flow', 'inlet', 'bt12'):
                    window[key] += hours * getattr(previous, key)
                if previous.evaporator is not None:
                    window['evaporator'] += hours * previous.evaporator
                    window['evaporator_hours'] += hours
            stopped = excluded or (not (on or current.defrost) and not previous.defrost)
            if on and window['active'] and abs(current.flow - window['flow']/window['active']) > 15.:
                self.window = None
                return False
            if starts or stopped or (window['hours'] >= 2. and not window['defrost']):
                if window['boundary'] or window['hours'] >= 2.:
                    saved = self._finish(current.time, window)
                self.window = None
            elif window['hours'] > 3.:
                self.window = None
        if self.window is None and (on or starts):
            self.window = dict.fromkeys(('hours','heat','electric','defrost','active','hz2',
                'frequency','flow','inlet','bt12','evaporator','evaporator_hours'), 0.)
            self.window['boundary'] = starts or restarts
        return saved

    def _finish(self, now, row):
        active = row['active']
        if active < .30 or row['hours'] > 3.01 or row['electric'] <= .03:
            return False
        hz = row['frequency'] / active
        deviation = sqrt(max(0., row['hz2'] / active - hz * hz))
        if deviation > max(12., hz * .2) or not 1. <= row['heat'] / row['electric'] <= 8.:
            return False
        evap = row['evaporator'] / row['evaporator_hours'] if row['evaporator_hours'] else None
        self.runs.append(Run(now, row['hours'], hz, row['flow']/active, row['inlet']/active,
                             row['bt12']/active, evap, row['heat'], row['electric'], row['defrost']))
        return True


@dataclass(frozen=True)
class Table:
    cells: tuple
    bands: tuple

    def lookup(self, hz, bt12):
        """Return support weight and its weighted heat and electrical corrections."""
        if not (20 <= hz <= 150 and 20 <= bt12 <= 75):
            return (0., 0., 0.)
        x = max(0., min(len(HZ_GRID)-1, (hz-HZ_GRID.start)/HZ_STEP))
        y = max(0., min(len(BT12_GRID)-1, (bt12-BT12_GRID.start)/BT12_STEP))
        i, j = int(x), int(y)
        a, b = x-i, y-j
        k, l = min(i+1, len(HZ_GRID)-1), min(j+1, len(BT12_GRID)-1)
        p, q, r, s = self.cells[i][j], self.cells[k][j], self.cells[i][l], self.cells[k][l]
        return tuple((1-b)*((1-a)*p[z]+a*q[z])+b*((1-a)*r[z]+a*s[z]) for z in range(3))

    def estimate(self, hz, bt12, heat_kw, duty):
        support, learned_heat, learned_duty = self.lookup(hz, bt12)
        return (heat_kw*(1-support) + hz*learned_heat,
                compressor_kw(hz, bt12)*(duty*(1-support) + learned_duty), support)


def make_table(runs, now, flow, inlet):
    """Interpolate independently supported speed/temperature points."""
    local = [r for r in runs if 0 <= now-r.end <= 21*86400
             and abs(flow-r.flow) <= 23. and abs(inlet-r.inlet) <= 3.]
    if len(local) < 4:
        return None

    def point(hz, bt12):
        matches = [(r, max(abs(hz-r.hz)/13, abs(bt12-r.bt12)/7,
                           abs(flow-r.flow)/24, abs(inlet-r.inlet)/3.1)) for r in local
                   if abs(hz-r.hz) < 13 and abs(bt12-r.bt12) < 7]
        near = sorted(matches, key=lambda pair: pair[1])[:10]
        if len(near) < 4:
            return (0., 0., 0.)
        holdout = max(near, key=lambda pair: pair[0].end)
        # Use aggregate cycle heat and electricity on the same elapsed-time
        # basis so defrost losses are not applied a second time.
        train = [r for r, _ in near if r is not holdout[0]]
        heat = median(r.heat_kwh / r.hours / r.hz for r in train)
        duty = median(r.electric_kwh / r.hours / compressor_kw(r.hz, r.bt12) for r in train)
        observed = holdout[0]
        actual_heat = observed.heat_kwh / observed.hours / observed.hz
        actual_duty = observed.electric_kwh / observed.hours / compressor_kw(observed.hz, observed.bt12)
        if abs(actual_heat-heat) > heat*.20 or abs(actual_duty-duty) > .20:
            return (0., 0., 0.)
        weight = min(.9, (1-near[0][1])*1.5)
        return weight, weight*heat, weight*duty

    cells = tuple(tuple(point(hz, bt12) for bt12 in BT12_GRID) for hz in HZ_GRID)
    bands = tuple(hz for hz, row in zip(HZ_GRID, cells) if any(cell[0] for cell in row))
    return Table(cells, bands) if bands else None
