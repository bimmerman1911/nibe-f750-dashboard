"""Learn sensible space heat from complete cycles and stable operating periods."""
from collections import deque
from dataclasses import asdict, dataclass
from math import isfinite, sqrt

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
    steady: bool = False
    limit: float | None = None
    mode: int | None = None
    active_hours: float | None = None
    reported_limit: float | None = None


class SpaceHeatHistory:
    def __init__(self):
        self.runs = deque(maxlen=400)
        self.window = None
        self.steady_window = None

    def reset_windows(self):
        self.window = self.steady_window = None

    def restore(self, rows):
        for row in rows:
            try:
                run = Run(**row)
                if (all(isfinite(v) for v in asdict(run).values() if v is not None)
                        and 0 < run.end and .3 <= run.hours <= 3.01 and 20 <= run.hz <= 150
                        and 50 <= run.flow <= 500 and 5 <= run.inlet <= 40 and 10 <= run.bt12 <= 80
                        and 0 < run.electric_kwh <= 4.*run.hours
                        and 1. <= run.heat_kwh / run.electric_kwh <= 8.
                        and (run.limit is None or 20 <= run.limit <= 150)
                        and (run.mode is None or run.mode in range(5))
                        and (run.active_hours is None or 0 < run.active_hours <= run.hours + 1e-6)
                        and 0 <= run.defrost_hours < run.hours):
                    self.runs.append(run)
            except (TypeError, ValueError):
                continue

    def merge(self, history):
        unique = {(round(run.end / 300), run.steady): run for run in history.runs}
        for run in self.runs:
            key = round(run.end / 300), run.steady
            if run.limit is not None or key not in unique:
                unique[key] = run
        self.runs.clear()
        self.runs.extend(sorted(unique.values(), key=lambda run: run.end))

    def observe(self, previous, current):
        """Close at a defrost or stop, or keep a long steady period without either."""
        def operating(sample):
            return sample.frequency >= 20 and not sample.defrost and sample.heat > 0

        if (previous is None or not 0 < current.time - previous.time <= 180 or previous.mode != current.mode
                or previous.dhw or previous.inline > .05 or previous.electric_kw is None):
            self.reset_windows()
            return False
        excluded = current.dhw or current.inline > .05
        if current.electric_kw is None and not excluded:
            self.reset_windows()
            return False
        was_on = operating(previous)
        on = not excluded and operating(current)
        starts = not excluded and current.defrost and not previous.defrost
        restarts = on and not (was_on or previous.defrost)
        saved = self._observe_steady(previous, current) if on and was_on else False
        if not (on and was_on):
            self.steady_window = None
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
                for key in ('frequency', 'flow', 'inlet', 'bt12', 'limit'):
                    window[key] += hours * getattr(previous, key)
                window['reported'] += hours * (previous.reported_limit or previous.limit)
                if previous.evaporator is not None:
                    window['evaporator'] += hours * previous.evaporator
                    window['evaporator_hours'] += hours
            stopped = excluded or (not (on or current.defrost) and not previous.defrost)
            if on and window['active'] and abs(current.flow - window['flow']/window['active']) > 15.:
                self.window = None
                return saved
            if starts or stopped:
                if window['boundary']:
                    saved = self._finish(current.time, window) or saved
                self.window = None
            elif window['hours'] > 3.:
                self.window = None
        if self.window is None and (on or starts):
            self.window = dict.fromkeys(('hours','heat','electric','defrost','active','hz2',
                'frequency','flow','inlet','bt12','evaporator','evaporator_hours','limit','reported'), 0.)
            self.window['boundary'] = starts or restarts
            self.window['mode'] = current.mode
        return saved

    def _observe_steady(self, previous, current):
        # A speed ramp must not make an otherwise useful plateau unusable.
        # Keep one sample per plateau so a long run cannot validate itself.
        window = self.steady_window
        if window is None:
            window = self.steady_window = {'reference': previous, 'hours': 0., 'saved': False,
                                           'heat': 0., 'electric_kw': 0., 'frequency': 0.,
                                           'flow': 0., 'inlet': 0., 'bt12': 0., 'limit': 0., 'reported': 0.}
        reference = window['reference']
        if any(abs(getattr(current, key) - getattr(reference, key)) > span
               for key, span in (('frequency', 5.), ('flow', 10.), ('inlet', 1.), ('bt12', 2.5))):
            self.steady_window = None
            return False
        if window['saved']:
            return False
        hours = (current.time - previous.time) / 3600.
        window['hours'] += hours
        for key in ('heat', 'electric_kw', 'frequency', 'flow', 'inlet', 'bt12', 'limit'):
            window[key] += hours * getattr(previous, key)
        window['reported'] += hours * (previous.reported_limit or previous.limit)
        if window['hours'] < .5 - 1e-8:
            return False
        window['saved'] = True
        if window['electric_kw'] <= .03 or not 1. <= window['heat'] / window['electric_kw'] <= 8.:
            return False
        self.runs.append(Run(current.time, window['hours'],
                             *(window[key] / window['hours'] for key in ('frequency', 'flow', 'inlet', 'bt12')),
                             current.evaporator, window['heat'], window['electric_kw'], 0., True,
                             window['limit']/window['hours'], current.mode, window['hours'],
                             window['reported']/window['hours']))
        return True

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
                             row['bt12']/active, evap, row['heat'], row['electric'], row['defrost'],
                             False, row['limit']/active, row['mode'], active, row['reported']/active))
        return True


@dataclass(frozen=True)
class Table:
    cells: tuple
    bands: tuple
    steady_cells: tuple = ()
    steady_bands: tuple = ()
    local_bands: tuple = ()

    def lookup(self, hz, bt12):
        """Return support weight and its weighted heat and electrical corrections."""
        return self._lookup(self.cells, hz, bt12)

    @staticmethod
    def _lookup(cells, hz, bt12):
        if not cells or not (20 <= hz <= 150 and 20 <= bt12 <= 75):
            return (0., 0., 0.)
        x = max(0., min(len(HZ_GRID)-1, (hz-HZ_GRID.start)/HZ_STEP))
        y = max(0., min(len(BT12_GRID)-1, (bt12-BT12_GRID.start)/BT12_STEP))
        i, j = int(x), int(y)
        a, b = x-i, y-j
        k, l = min(i+1, len(HZ_GRID)-1), min(j+1, len(BT12_GRID)-1)
        p, q, r, s = cells[i][j], cells[k][j], cells[i][l], cells[k][l]
        return tuple((1-b)*((1-a)*p[z]+a*q[z])+b*((1-a)*r[z]+a*s[z]) for z in range(3))

    def estimate(self, hz, bt12, heat_kw, duty, heat_availability=None, *, cycle=None, hours=0.):
        support, learned_heat, learned_duty = self.lookup(hz, bt12)
        if cycle is not None and support:
            # The map already weights both contributions by local evidence.
            # Keep them separate from nominal capacity and short plateaus,
            # which have no independent information about defrost duty.
            cycle[0] += hours * hz * learned_heat
            cycle[1] += hours * compressor_kw(hz, bt12) * learned_duty
        steady_weight, active_heat, _ = self._lookup(self.steady_cells, hz, bt12)
        if steady_weight:
            # A plateau measures active output. Apply independent downtime
            # evidence, or the same conservative 2.0/2.4 sustained prior.
            availability = min(duty, 2. / 2.4) if heat_availability is None else heat_availability
            heat_kw = heat_kw * (1. - steady_weight) + hz * active_heat * availability
        return (heat_kw*(1-support) + hz*learned_heat,
                compressor_kw(hz, bt12)*(duty*(1-support) + learned_duty),
                support + (1.-support) * steady_weight)


def space_heating_estimate(hz, bt12, sustained_heat_kw, slot, table, blocked=0., clear=0.,
                           *, cycle=None, hours=0.):
    """Share the same speed, temperature and defrost basis in both planners."""
    minutes = slot.get('defrost_minutes_per_hour')
    availability = (max(.3, 1. - minutes / 60.) if minutes is not None else None)
    if slot.get('capacity_source') == 'Observed ventilation performance':
        availability = slot['ventilation_duty']
    duty = availability if availability is not None else slot.get('ventilation_duty', 1.)
    if table is not None:
        heat, power, support = table.estimate(hz, bt12, sustained_heat_kw, duty, availability,
                                             cycle=cycle, hours=hours * (1.-blocked))
    else:
        heat, power, support = sustained_heat_kw, compressor_kw(hz, bt12) * duty, 0.
    if blocked or clear:
        # Replace the sustained estimate in the explicitly resolved fraction:
        # zero in defrost, active output immediately afterwards. The rest
        # keeps the original measured cycle (including its usual downtime).
        average = max(0., 1. - blocked - clear)
        if clear:
            rated = compressor_kw(hz, bt12)
            heat_duty = availability if availability is not None else (
                2./2.4 if slot.get('capacity_source') == 'Provisional sustained output' else duty)
            # Cycle COP observations already include lost heat AND electricity.
            # Their power ratio estimates the duty embedded in the blended heat.
            if support and rated > 0.:
                heat_duty = min(heat_duty, power / rated)
            active_heat = heat / max(.8, min(1., heat_duty))
            heat = average*heat + clear*active_heat
            power = average*power + clear*rated
        else:
            heat *= average
            power *= average
    return heat, power, support
