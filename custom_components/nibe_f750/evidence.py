"""Immutable planner inputs and bounded local evidence. No Home Assistant imports."""
from base64 import b64decode, b64encode
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import zlib

from .engine import TELEMETRY, C1, C2, DHW, PRIORITY, ROOM1, ROOM2, SUPPLY, REQUIRED, fresh

SCHEMA = 1
MAX_PLANS = 96
MAX_ENCODED = 4 * 1024 * 1024
MAX_DECODED = 8 * 1024 * 1024
# Only plant readings. Never copy hass.states, device IDs, options or registry data.
INPUTS = tuple(dict.fromkeys((*TELEMETRY, 'sensor.vp_status', 'sensor.vp_status_compressor',
    'sensor.vp_heating_curve', 'number.vp_start_compressor', 'number.vp_start_diff_additional_heat',
    'sensor.vp_exhaust_air_bt20', 'sensor.vp_extract_air_bt21', 'sensor.vp_exhaust_air_fan_speed',
    'sensor.vp_value_air_velocity_sensor_bs1', 'sensor.vp_decrease_from_reference_value',
    'sensor.utetemperatur_smhi', 'sensor.vp_evaporator_bt16')))
REPORTS = (C1, C2, DHW, PRIORITY, ROOM1, ROOM2, SUPPLY, REQUIRED, 'sensor.vp_degree_minutes_2',
           'sensor.vp_current_compressor_frequency', 'select.vp_set_max_electrical_add',
           'sensor.vp_power_internal_add_heat', 'sensor.vp_exhaust_air_fan_speed',
           'sensor.vp_hot_water_charging_bt6', 'sensor.vp_hot_water_top_bt7')


@lru_cache(maxsize=1)
def version():
    return json.loads(Path(__file__).with_name('manifest.json').read_text())['version']


def readings(states, now):
    result = {}
    for key in INPUTS:
        state = states.get(key)
        if state is None:
            continue
        reported = getattr(state, 'last_reported', None)
        changed = getattr(state, 'last_changed', None)
        result[key] = {'value': state.state, 'age_s': now - reported.timestamp() if reported else None,
                       'changed': changed.timestamp() if changed else None,
                       'attributes': {k: state.attributes[k] for k in
                           ('unit_of_measurement', 'min', 'max', 'step', 'restored', 'options')
                           if k in state.attributes}}
    return result


class SearchTrace:
    """Run-length encode budget decisions. Solver proposals are external inputs."""
    def __init__(self):
        self.checks = []
        self.proposals = []

    def checkpoint(self, value):
        if type(value) is bool and self.checks and self.checks[-1][0] is value:
            self.checks[-1][1] += 1
        else:
            self.checks.append([value, 1])
        return value

    def solve(self, solver):
        try:
            schedule, info = solver()
        except (ImportError, ValueError, RuntimeError) as err:
            self.proposals.append({'error': type(err).__name__})
            raise
        self.proposals.append({'schedule': schedule.heat_kw if schedule else None, 'info': info})
        return schedule, info


def selection(plan):
    return {'commands': plan['commands'], 'reason': plan['message'], 'score': plan['selection_score'],
            'electricity_sek': plan['model_cost'], 'strategy': plan['planning'].get('strategy'),
            'recovery_deadline': plan['planning'].get('recovery_deadline')}


def record(*, now, states, model, response, market, weather, slots, stages, low, high,
           gate, incumbent, trace, initial, result, locks):
    """Called in the planner worker. Freeze only information available in this cycle."""
    previous = None
    if incumbent and 0 <= now - incumbent.get('generated_at', 0) <= 1200 and incumbent.get('commands'):
        previous = {'generated_at': incumbent['generated_at'], 'commands': incumbent['commands'],
                    'planning': {'recovery_deadline': incumbent.get('planning', {}).get('recovery_deadline')}}
    planning = initial['planning']
    work = {k: planning[k] for k in ('expanded', 'total_expanded', 'search_seconds', 'search_limited',
            'candidate_schedules', 'timing_comparison', 'dispatch') if k in planning}
    work['checks'] = trace.checks
    work['proposals'] = trace.proposals
    work['fan_replay_expansions'] = [p['expanded'] for p in stages[1:]]
    tables = model.get('_space_heat_tables', {})
    # The original market's terminal conditions are common to all fan schedules.
    frozen = {'schema': SCHEMA, 'version': version(), 'at': now, 'planner': result['planner'],
              'inputs': readings(states, now), 'prices': market, 'weather': weather,
              'base_slots': slots, 'stages': [p['slots'] for p in stages],
              'model': {k: v for k, v in model.items() if k not in ('_market', '_space_heat_tables')},
              'tables': [[flow, table.cells, table.steady_cells] for flow, table in tables.items()],
              'response': response, 'min_hz': low, 'max_hz': high, 'command_not_before': gate,
              'recovery_hz': model['_market'].recovery.get('ventilation_max_hz') if '_market' in model else None,
              'locks': locks, 'incumbent': previous, 'work': work,
              'candidates': planning.get('candidate_costs', []),
              'initial_selection': selection(initial), 'selected': selection(result),
              'ventilation': result.get('ventilation'), 'inline_windows': (result.get('inline_plan') or {}).get('windows', [])}
    payload = json.dumps(frozen, separators=(',', ':'), allow_nan=False).encode()
    if len(payload) > MAX_DECODED:
        raise ValueError('Replay record too large')
    packed = b64encode(zlib.compress(payload, 3)).decode('ascii')
    return {'plan_id': sha256(payload).hexdigest()[:24], 'at': now, 'version': version(),
            'planner': result['planner'], 'payload': packed}


def unpack(entry):
    if len(entry['payload']) > MAX_ENCODED:
        raise ValueError('Oversized replay')
    decoder = zlib.decompressobj()
    raw = decoder.decompress(b64decode(entry['payload'], validate=True), MAX_DECODED + 1)
    if (len(raw) > MAX_DECODED or not decoder.eof or decoder.unused_data
            or sha256(raw).hexdigest()[:24] != entry['plan_id']):
        raise ValueError('Invalid or incomplete replay data')
    data = json.loads(raw)
    if data['schema'] != SCHEMA or data['version'] != version():
        raise ValueError(f"Use integration v{data['version']} to replay this plan")
    return data


class History:
    """Cap encoded storage as well as count. Repeated cached plans cost nothing."""
    def __init__(self):
        self.plans = {}

    def add(self, entry):
        key = entry['plan_id']
        if key in self.plans or len(entry['payload']) > MAX_ENCODED:
            return False
        self.plans[key] = entry
        while len(self.plans) > MAX_PLANS or sum(len(e['payload']) for e in self.plans.values()) > MAX_ENCODED:
            del self.plans[next(iter(self.plans))]
        return True

    def restore(self, data):
        for entry in (data or {}).get('plans', [])[-MAX_PLANS:]:
            if isinstance(entry, dict) and isinstance(entry.get('plan_id'), str) and isinstance(entry.get('payload'), str):
                self.add(entry)

    def dump(self):
        return {'plans': list(self.plans.values())}

    def export(self, records):
        return {**self.dump(), 'outcomes': {row['plan_id']: row.get('outcomes', {})
                                            for row in records if row.get('plan_id') in self.plans}}


def observe(record, states, now):
    """Keep later pump reports separate from the immutable decision inputs."""
    at = record['generated_at']
    if not record.get('plan_id') or not 0 < now - at <= 1800:
        return
    reports = record.setdefault('outcomes', {}).setdefault('reports', [])
    if reports and now - reports[-1]['at'] < 240:
        return
    values = {key: [states[key].state, states[key].last_reported.timestamp()] for key in REPORTS
              if fresh(states.get(key), now) and at < states[key].last_reported.timestamp() <= now}
    if values and (not reports or reports[-1]['values'] != values):
        reports.append({'at': now, 'values': values})


def decision(record, now, status, control, attempts, blocked):
    events = record.setdefault('outcomes', {}).setdefault('decisions', [])
    event = {k: control[k] for k in ('mode', 'reason', 'dhw_reason', 'offset_c1', 'dhw',
             'room_override', 'offset_override', 'resolved_offsets',
             'pending_writes', 'locked', 'hold_until', 'command_not_before') if k in control}
    if (event.get('command_not_before') or 0.) <= now:
        event.pop('command_not_before', None)
    if control.get('ventilation'):
        event['fan_reason'] = control['ventilation'].get('reason')
    if control.get('inline_heat'):
        event['inline_state'] = control['inline_heat'].get('state')
    event.update(status=status, blocked=blocked, attempts=attempts)
    if not events or attempts or events[-1]['decision'] != event:
        events.append({'at': now, 'decision': event})
        del events[1:-24]  # retain first dispatch plus the latest changes
        return True
    return False
