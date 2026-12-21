"""Schedule Normal and Economy using only tank state and electricity prices."""
from dataclasses import dataclass
from datetime import datetime
from math import ceil, isfinite
from zoneinfo import ZoneInfo

from .coordination import COMMAND_SECONDS
from .defrost import overlap
from .dhw import charge, charging_now, next_deadline, policy, tank_step, tank_temperature
from .engine import DHW, HEATING_OFF_OFFSET, fresh
from .economics import electricity_kwh
from .market import Market, simulation_slots
from .space_heat import compressor_kw


@dataclass(slots=True)
class TankState:
    water: float
    mode: str
    charging: bool
    pending: bool
    completed: str | None
    cost: float = 0.
    deficit: float = 0.
    morning_shortfall: float = 0.
    switches: int = 0
    parent: object = None
    command: dict | None = None
    steps: list | None = None
    frost_cycle: bool = False


def plan(slots, states, now, model, command_not_before, budget):
    water = tank_temperature(states, now)
    native = states.get(DHW)
    if water is None or not fresh(native, now) or native.state not in ('Normal', 'Economy', 'Lux'):
        raise ValueError('Fresh tank and hot-water mode readings are needed')
    zone = ZoneInfo(model['timezone'])
    profile = model.get('dhw_profile', [model['dhw_draw_kw']] * 24)
    if len(profile) != 24 or any(not isfinite(draw) or draw < 0 for draw in profile):
        raise ValueError('Invalid hourly hot-water demand')
    end = slots[-1]['end']
    first_write = min(end, now + ceil(max(0., command_not_before - now) / 60.) * 60.)
    full = model['tank_max_c'] - .5
    hz = model['frequency_reference_hz']
    if not 0 < hz <= 150:
        raise ValueError('Invalid compressor frequency limit')
    supply = model.get('dhw_supply_c', 55.)
    cop = max(1., model['dhw_heat_kw'] / compressor_kw(hz, supply))
    market = Market(slots)
    slots = simulation_slots(slots)
    tail_price = market.terminal_price / cop
    today = datetime.fromtimestamp(now, zone).date().isoformat()
    initial = TankState(water, native.state, charging_now(states, now),
                        model.get('dhw_morning_pending', False),
                        today if model.get('dhw_morning_completed') else None)
    frost = model.get('defrost')
    initial.frost_cycle = bool(frost and frost['weight'])

    def rank(candidate):
        remaining = max(0., full - candidate.water) * model['tank_capacity_kwh_per_k']
        return (candidate.deficit, candidate.morning_shortfall, candidate.cost + remaining * tail_price,
                candidate.switches)

    beam = [initial]
    expanded = 0
    cursor, index = now, 0
    while cursor < end - 1e-6:
        budget.check_cancelled()
        locked = cursor < first_write
        stop = min(end, first_write if locked else cursor + COMMAND_SECONDS)
        deadline = next_deadline(cursor, zone.key)
        slices = []
        time = cursor
        while time < stop - 1e-6:
            while slots[index]['end'] <= time:
                index += 1
            row = slots[index]
            until = min(stop, row['end'], deadline if time < deadline else end)
            slices.append((row, time, until))
            time = until
        date = datetime.fromtimestamp(cursor, zone).date().isoformat()
        candidates = []
        for previous in beam:
            reserve = policy(previous.water, previous.charging, False, cursor, {
                **model, 'dhw_morning_pending': previous.pending,
                'dhw_morning_completed': previous.completed == date,
            }, allow_pause=True)
            modes = (previous.mode,) if locked else ('Normal',) if reserve['dhw'] == 'Normal' else ('Economy', 'Normal')
            for mode in modes:
                node = TankState(previous.water, mode, previous.charging, reserve['dhw_morning_override'],
                                 previous.completed, previous.cost, previous.deficit, previous.morning_shortfall,
                                 previous.switches + int(mode != previous.mode), previous, steps=[],
                                 frost_cycle=previous.frost_cycle)
                for row, start, until in slices:
                    elapsed = (until - start) / 3600.
                    draw = profile[datetime.fromtimestamp(start, zone).hour]
                    blocked = overlap(frost, start, until)[0] if node.frost_cycle else 0.
                    heat, fraction, _, node.charging = charge(node.water, mode != 'Economy', node.charging,
                                                              elapsed, model, draw=draw, blocked=blocked)
                    if node.frost_cycle and not node.charging and not frost['active'] and start <= frost['start']:
                        node.frost_cycle = False
                        blocked = 0.
                    node.water = tank_step(node.water, elapsed, heat, model, draw)
                    power = compressor_kw(hz * fraction, supply) if fraction > 0 else 0.
                    node.cost += electricity_kwh(power * elapsed, row.get('ventilation_fan_kw', 0.), elapsed) * row['price']
                    node.deficit += elapsed * max(0., model['tank_min_c'] - node.water)**2
                    if until == deadline:
                        node.morning_shortfall += max(0., full - node.water)
                    if node.water >= full:
                        node.pending = False
                        local = datetime.fromtimestamp(until, zone)
                        if local.hour >= 6:
                            node.completed = local.date().isoformat()
                    node.steps.append({**row, 'start': start, 'end': until, 'dt': elapsed,
                                       'offset': HEATING_OFF_OFFSET, 'dhw_mode': mode,
                                       'action': 'dhw' if fraction > 0 else 'off', 'hz': hz * fraction,
                                       'water': node.water, 'room': None, 'compressor_kw': power, 'inline_kw': 0.})
                    if blocked:
                        node.steps[-1]['defrost_minutes'] = blocked * elapsed * 60.
                action = 'dhw' if any(r['action'] == 'dhw' for r in node.steps) else 'off'
                if not locked and mode == 'Normal' and reserve['dhw'] == 'Economy' and action == 'off':
                    continue
                node.command = {'start': cursor, 'end': stop, 'offset': HEATING_OFF_OFFSET,
                                'locked': locked, 'dhw_mode': mode, 'action': action,
                                'economic_pause': mode == 'Economy' and reserve['dhw_economic_pause']}
                candidates.append(node)
                expanded += 1
        diverse = {}
        for node in sorted(candidates, key=rank):
            key = (round(node.water, 1), node.mode, node.charging, node.pending, node.completed, node.frost_cycle)
            diverse.setdefault(key, node)
        beam = list(diverse.values())[:18]
        cursor = stop

    selected = min(beam, key=rank)
    steps, commands = [], []
    node = selected
    while node.parent is not None:
        steps.extend(reversed(node.steps))
        commands.append(node.command)
        node = node.parent
    return {'status': 'Adaptive schedule', 'planner': 'dhw', 'space_heating_enabled': False,
            'message': 'Space heating off. Optimising hot water.', 'model': model, 'horizon_end': end,
            'steps': list(reversed(steps)), 'commands': list(reversed(commands)),
            'initial_room': None, 'initial_water': water, 'model_cost': selected.cost,
            'selection_score': list(rank(selected)),
            'planning': {'expanded': expanded, 'strategy': 'Hot water only',
                         'terminal_market_price': market.terminal_price,
                         'terminal_water_heat_value_sek_per_kwh': tail_price},
            'inline_kwh': 0., 'compressor_only': True, 'dhw_deadline_shortfall_c': selected.morning_shortfall}
