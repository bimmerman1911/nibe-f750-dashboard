"""Read forecasts/prices through HA integrations; no credentials or pump setters."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import logging
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util
from .engine import C1, REQUIRED, ROOM1, ROOM2, number, fresh, PRICE
from .predictive import prices, timeline_from_points, weather_points, DEFAULTS, active_compressor_heat
from .joint import plan as joint_plan, _search as replay_plan, native_curve_plan
from .economics import plan_limits, publish_recovery
from .evidence import SearchTrace, record
from .inline import compare_windows, needs_inline_heat, supports_window, START_GRACE
from .plan_costs import DailyReference, day_bounds, reserve_at, restore_readings, usage
from .cost_comparison import native_profile
from .offset import inputs
from .native_curve import DEFAULT_OFFSET
from .native_supply import calibrate_plant
from .dhw import TANK_SENSORS, next_deadline, tank_temperature
from .dhw_plan import plan as plan_dhw
from .defrost import DefrostHistory, active as defrosting, initial_defrost
from .market import Market
from .work import PlanningBudget, ReservedBudget
from .building import AIR_HEAT, BT1, planning_capacity
from .airflow import airflow, fan_percent, fan_power_kw, observed_mode
from .local_weather import anchor_smhi, correct_outdoor
from .ventilation import (INLET, PRESETS, apply_coasting, plan_slots as ventilation_slots,
                          preset_performance, read_number)
from .cop_map import fit_cop_map
from .temporary_heat import NO_HEAT
from .plan_story import window_price
from .pump_validation import prediction

_LOGGER = logging.getLogger(__name__)


class Predictor:
    def __init__(self, hass, options=None):
        self.hass=hass
        self.options=options or {}
        self.last_refresh=None
        self.retry_after=900
        self.adaptive_model={}
        self.learning={}
        self.offset_response={}
        self.air_limit=None
        self.command_not_before=0.
        self.inline_used_until=0.
        self.inline_heat_allowed = False
        self.space_heating_enabled = True
        self.ventilation = None
        self.day_reference = None
        self.defrost_observation = (None, None)
        self.replay_entry = None
        self.locks = {}
        self.result={'status':'Waiting for forecast','message':'Loading prices and hourly weather.', 'steps':[]}

    def _primary_target_drifted(self, states, now):
        if not self.space_heating_enabled:
            return False
        baseline = self.result.get('planning', {}).get('initial_state', {})
        target, offset = (number(states[e].state) if fresh(states.get(e), now) else None
                          for e in (REQUIRED, C1))
        old_target, old_offset = (number(baseline.get(key)) for key in ('required', 'offset'))
        if None in (target, offset, old_target, old_offset):
            return False
        gain = (number(self.result.get('offset_response', {}).get('offset_gain'))
                or number(self.offset_response.get('offset_gain')) or 2.5)
        expected = old_target + gain * (offset - old_offset)
        return abs(target - expected) >= 1.

    async def _weather(self, states, now):
        candidates = [s for e, s in states.items() if e.startswith('weather.') and s.state not in ('unknown', 'unavailable')]
        weather_id = self.options.get('weather_entity')
        if not weather_id:
            from homeassistant.helpers import entity_registry as er
            registry = er.async_get(self.hass)
            smhi = [s for s in candidates if (entry := registry.async_get(s.entity_id)) and entry.platform == 'smhi']
            chosen = smhi if smhi else candidates
            if len(chosen) != 1:
                raise ValueError('Select one hourly weather entity in integration options')
            weather_id = chosen[0].entity_id
        weather = states.get(weather_id)
        if weather is None:
            raise ValueError('Hourly weather entity unavailable')
        response = await self.hass.services.async_call('weather', 'get_forecasts',
            {'entity_id': weather_id, 'type': 'hourly'}, blocking=True, return_response=True)
        points = weather_points(response[weather_id]['forecast'], weather.attributes.get('temperature_unit'))
        return weather_id, anchor_smhi(points, states, weather, now)

    async def async_update(self, states, now):
        zone = ZoneInfo(getattr(getattr(self.hass, 'config', None), 'time_zone', 'Europe/Stockholm'))
        day_start, day_end = day_bounds(now, zone)
        # A missing forecast can be intentional (a fan change or a sensor
        # gap). Only construct a snapshot if no observer handled this tick.
        observed_at, event = self.defrost_observation
        if observed_at != now:
            snapshot = DefrostHistory()
            snapshot.observe(states, now)
            event = snapshot.outlook
        previous = (self.result.get('model') or {}).get('defrost') or {}
        # A first credible warning or a real start/end should not wait for
        # the next optimisation quarter. Never move the actuator write gate.
        if self.last_refresh is not None and self.result.get('steps'):
            if (bool(previous.get('active')) != bool(event and event['active'])
                    or (bool(event and event['weight']) != bool(previous.get('weight'))
                        and now-self.last_refresh >= 120)
                    or (previous.get('weight') and previous['end'] <= now)):
                self.last_refresh = None
        if self.last_refresh is not None and day_start <= self.last_refresh and now-self.last_refresh < self.retry_after:
            if now < self.command_not_before or not self._primary_target_drifted(states, now):
                return self.result
        self.last_refresh=now
        self.replay_entry = None
        self.retry_after=900
        budget=PlanningBudget(seconds=24.)
        heating = self.space_heating_enabled
        try:
            try:
                weather_id, points = (await self._weather(states, now) if heating
                                      else await asyncio.wait_for(self._weather(states, now), timeout=5.))
            except Exception:
                if heating:
                    raise
                weather_id, points = None, []
            entity=states.get(PRICE)
            attrs=entity.attributes if entity else {}
            unpublished=False
            if attrs.get('raw_today'):
                upcoming=(attrs.get('raw_tomorrow') or []) if attrs.get('tomorrow_valid') is not False else []
                market=prices(list(attrs['raw_today'])+list(upcoming),attrs.get('unit_of_measurement'))
                unpublished=not bool(upcoming)
            else:
                from homeassistant.helpers import entity_registry as er
                registry=er.async_get(self.hass)
                entry=registry.async_get(PRICE)
                config_id=entry.config_entry_id if entry else None
                if not config_id:
                    ids={e.config_entry_id for e in registry.entities.values() if e.platform=='nordpool' and e.config_entry_id}
                    config_id=next(iter(ids)) if len(ids)==1 else None
                if not config_id:
                    raise ValueError('Timestamped Nord Pool prices unavailable or multiple price integrations found')
                date=dt_util.now().date()
                async def fetch(day):
                    r=await self.hass.services.async_call('nordpool','get_prices_for_date',
                      {'config_entry':config_id,'date':day.isoformat(),'areas':['SE3'],'currency':'SEK'},
                      blocking=True,return_response=True)
                    return r['SE3']
                today=await fetch(date)
                try:
                    tomorrow=await fetch(date+timedelta(days=1))
                except Exception:
                    tomorrow=[];unpublished=True
                market=prices(today+tomorrow,'SEK/MWh')
            weather_slots = timeline_from_points(market, points, now)
            local_weather = correct_outdoor(weather_slots, self.options) if weather_slots else {}
            slots = weather_slots
            if not heating:
                weather_by_start = {slot['start']: slot for slot in weather_slots}
                slots = timeline_from_points(market, None, now)
                for slot in slots:
                    weather_sample = weather_by_start.get(slot['start'])
                    if weather_sample:
                        slot.update({key: weather_sample[key] for key in ('outdoor_at', 'outdoor')})
            if not slots:
                raise ValueError('No continuous known-price and weather interval is available' if heating
                                 else 'No continuous electricity price interval is available')
            bt1 = states.get(BT1)
            measured = number(bt1.state) if fresh(bt1, now) else None
            if measured is not None and not -55 <= measured <= 50:
                measured = None
            required = (ROOM1, ROOM2, *TANK_SENSORS)
            if heating and not all(fresh(states.get(e),now) and number(states[e].state) is not None for e in required):
                raise ValueError('Fresh room and tank readings are needed for predictions')
            room = (float(states[ROOM1].state) + float(states[ROOM2].state)) / 2 if heating else None
            tank = (sum(float(states[e].state) for e in TANK_SENSORS) / 2 if heating else tank_temperature(states, now))
            frequency=states.get('sensor.vp_max_compressor_frequency')
            max_hz=number(frequency.state) if frequency and fresh(frequency,now) else None
            if max_hz is None:
                raise ValueError('Fresh reported compressor frequency limit is needed')
            minimum=states.get('sensor.vp_min_compressor_frequency')
            min_hz=number(minimum.state) if minimum and fresh(minimum,now) else 20.
            model={**DEFAULTS, **{k:v for k,v in self.options.items() if k in DEFAULTS}, **self.adaptive_model}
            model['room2_target_c'] = self.options.get('room2_target_c', model['room_target_c'])
            model['timezone']=zone.key
            fan_max_w = self.options.get('ventilation_fan_power_w', 140.)
            current_fan_kw = fan_power_kw(fan_percent(states, now), fan_max_w)
            if event:
                model['defrost'] = event
            for slot in slots:
                # Preset trials override this when ventilation is managed.
                slot['ventilation_fan_kw'] = current_fan_kw
                slot['local_hour']=datetime.fromtimestamp(slot['start'],zone).hour
                slot['dhw_deadline']=slot['start']<next_deadline(slot['start'],model['timezone'])<=slot['end']
            model['auxiliary_limit_kw'] = model['auxiliary_step_kw'] = 0.
            requested_kw = self.options.get('inline_max_kw', 6.5)
            can_plan_inline = supports_window(states, now, requested_kw)
            priority=states.get('sensor.vp_priority')
            running=states.get('sensor.vp_current_compressor_frequency')
            measured_hz = number(running.state) if fresh(running, now) else None
            on = (measured_hz or 0.) > 0.
            model['initial_mode']='dhw' if on and priority and priority.state=='Hot water' else 'heat' if on and priority and priority.state=='Heating' else 'off'
            bt12=states.get('sensor.vp_condenser_bt12')
            if bt12 and fresh(bt12,now) and number(bt12.state) is not None:
                model['dhw_supply_c' if model['initial_mode']=='dhw' else 'supply_c']=float(bt12.state)
            # Keep the thermal proxy on its reported-frequency basis. Reducing
            # attainable speed must not pretend full nominal heat is available.
            model['frequency_reference_hz']=max_hz
            if heating and self.air_limit is not None:
                model['air_limit']=self.air_limit.estimate(states,now,max_hz,min_hz)
                max_hz=model['air_limit']['effective_max_hz']
                if max_hz is None:raise ValueError('Qualified compressor capacity unavailable; collecting operating history')
                if max_hz<min_hz:raise ValueError('Estimated evaporator capacity is below the native minimum speed')
            building = dict(model.get('building_heat_loss', {}))
            samples = building.pop('capacity_samples', [])
            space_heat_runs = building.pop('space_heat_runs', ())
            flow = model.get('air_limit', {}).get('airflow_m3h')
            supply_state = states.get('sensor.vp_supply_line_bt61')
            current_supply = number(supply_state.state) if fresh(supply_state, now) else None
            active_kw = model.get('active_compressor_heat_kw', active_compressor_heat(self.options))
            if flow is None:
                flow = airflow(states, now)
            reference_flow = building.get('reference_airflow_m3h')
            loss_delta = 0.
            if reference_flow is not None:
                planning_flow = flow if flow is not None and 50 <= flow <= 500 else reference_flow
                loss_delta = AIR_HEAT * (planning_flow - reference_flow)
                building['planning_airflow_m3h'] = planning_flow
                building['effective_heat_loss_kw_per_k'] = max(.001, building['heat_loss_kw_per_k'] + loss_delta)
            current_fan = observed_mode(states, now)
            def prepare_capacity(rows, volume, frequency):
                for slot in rows:
                    temperature_change = measured - slot['outdoor'] if measured is not None else 0.
                    supply = max(24., min(55., (current_supply or 35.) + .8 * temperature_change))
                    estimate = planning_capacity(samples, slot['outdoor'], supply, volume, frequency, active_kw, current_fan)
                    slot['sustained_heat_kw'] = estimate['heat_kw']
                    slot['defrost_minutes_per_hour'] = estimate['defrost_minutes_per_hour']
                    slot['capacity_source'] = estimate['source']
                    if reference_flow is not None:
                        effective = volume if volume is not None and 50 <= volume <= 500 else reference_flow
                        slot['ventilation_loss_delta'] = AIR_HEAT * (effective - reference_flow)
            if heating:
                prepare_capacity(slots, flow, max_hz)
                building['sustained_heat_kw'] = slots[0]['sustained_heat_kw']
                building['defrost_minutes_per_hour'] = slots[0]['defrost_minutes_per_hour']
                building['capacity_source'] = slots[0]['capacity_source']
                building['active_compressor_heat_kw'] = active_kw
            model['building_heat_loss'] = building
            # Pure model evaluation stays off HA's event loop.
            response=dict(self.offset_response)
            inline_allowed = self.inline_heat_allowed
            daily = self.day_reference
            if not daily or daily['day'] != day_start:
                first = DailyReference()
                first.observe(states, now, zone)
                daily = first.snapshot()

            def preset_limit(_mode, volume):
                if self.air_limit:
                    estimate = self.air_limit.estimate(states, now, model['frequency_reference_hz'], min_hz,
                                                       flow_override=volume)
                    return estimate['effective_max_hz']
                return max_hz

            def default_cost(context, curve):
                if not daily:
                    return None, 'Missing starting readings'
                if curve is None:
                    return None, 'Heating curve unavailable'
                comparison_budget = PlanningBudget(seconds=2.)
                comparison_budget.deadline = min(comparison_budget.deadline, budget.deadline)
                comparison_budget.cancelled = budget.cancelled
                comparison_budget.check()
                start = daily['time']
                observed = [(start, daily['outside']), *(
                    (t, value) for t, value in daily['outdoor'] if start < t < now)]
                if measured is not None and start < now:
                    observed.append((now, measured))
                past = (timeline_from_points(market, observed, start, end_at=now, max_weather_gap=1800.)
                        if start < now else [])
                reached = past[-1]['end'] if past else start
                # Only continue into forecast weather when the measured weather
                # reaches the join. Keep any usable prefix if a gap stops it.
                upcoming = ([{**slot, 'end': min(slot['end'], day_end)}
                             for slot in slots if slot['start'] < day_end] if reached == now else [])
                rows = past + upcoming
                if not rows:
                    return None, 'Missing weather or prices'
                ref_states = states if start == now else restore_readings(daily['readings'])
                initial = inputs(ref_states, start, active_kw, planning=True)
                if initial is None:
                    return None, 'Missing starting readings'
                normal_flow = PRESETS[0][1] if context else flow
                normal_hz = max_hz
                for row in rows:
                    row['ventilation_fan_kw'] = current_fan_kw
                prepare_capacity(rows, flow, max_hz)
                if context:
                    observed = [run for run in context['runs'] if run.mode == 0]
                    rows, _ = preset_performance(rows, context, model, now, min_hz, 0,
                                                 preset_limit(0, normal_flow), observed, fallback=True)
                    normal_hz = rows[0]['ventilation_max_hz']
                reference_model = {**model, '_space_heat_flow': round(normal_flow, 1) if normal_flow else None,
                                   'dhw_morning_pending': False, 'dhw_morning_completed': False,
                                   'auxiliary_limit_kw': requested_kw if inline_allowed and can_plan_inline else 0.}
                inventory_source = 'live'
                if start < now:
                    # The two policies share the initial coil state only. Never
                    # apply a later Smart Control defrost to the independent run.
                    reference_model.pop('defrost', None)
                    initial_frost = initial_defrost(ref_states, start, daily.get('defrost_cycles', ()))
                    if initial_frost:
                        reference_model['defrost'] = initial_frost
                    # The present heat inventory belongs to the live plan. Keep
                    # the original day's inventory even when the pump is off.
                    stored = daily.get('stored_heat_kw')
                    inventory_source = 'day anchor' if stored is not None else 'reconstructed from starting output'
                    if stored is None:
                        stored = initial['heat']
                    reference_model['building_heat_loss'] = {**building, 'stored_heat_kw': stored}
                    reference_model['initial_heat_kw'] = stored
                    reference_model['temporary_heat'] = daily.get('temporary_heat', NO_HEAT)
                    reference_model['_warmth_history'] = [
                        (at, profile) for at, profile in daily.get('warmth', ()) if start < at < now]
                    reference_model['_warmth_history'].append((now, model.get('temporary_heat', NO_HEAT)))
                reference = native_curve_plan(rows, ref_states, start, reference_model, response,
                                              min_hz, normal_hz, curve, comparison_budget, response.get('emitter'))
                steps = reference['steps']
                reference_model = reference['model']
                # Cut the recovery market at local midnight, even with tomorrow's prices.
                endpoint = reference['planning']
                recovery = {
                    'price': endpoint['terminal_market_price'],
                    'building_kwh_per_c': reference_model['thermal_capacity_kwh_per_k'],
                    'tank_kwh_per_c': reference_model['tank_capacity_kwh_per_k'],
                    'space_cop': endpoint['terminal_space_cop'],
                    'tank_cop': endpoint['terminal_water_cop'],
                }
                reason = None
                if start > day_start + 1.:
                    reason = 'Missing midnight readings'
                elif reached < now or steps[-1]['end'] < day_end - 1.:
                    reason = 'Missing weather or prices'
                return {'day': day_start, **usage(steps, day_start, day_end), 'curve': asdict(curve),
                        'initial_defrost': reference_model.get('defrost') if start < now else None,
                        'profile': native_profile(steps, reference_model, day_start, day_end),
                        'end_rooms_c': [steps[-1]['room1'], steps[-1]['room2']], 'end_tank_c': steps[-1]['water'],
                        'reserve': reserve_at(steps, day_end), 'recovery': recovery,
                        'capacity_sources': sorted({row['capacity_source'] for row in rows}),
                        'initial_stored_heat_kw': reference['planning']['initial_state']['stored_heat_kw'],
                        'inventory_source': inventory_source, 'supply_response': response['supply_response'],
                        'start_dm': response['start_dm'], 'aux_dm': response['aux_dm']}, reason

            trace = SearchTrace()
            stages = []
            incumbent = self.result
            gate = self.command_not_before
            locks = {**self.locks, 'inline_heat_allowed': inline_allowed, 'inline_used_until': self.inline_used_until}

            def finish(result, initial, upper):
                # Only compressed, whitelisted evidence crosses the worker boundary.
                # Failure to archive must never turn a valid plan into fallback.
                entry = None
                if result.get('commands') and 'selection_score' in result:
                    try:
                        entry = record(now=now, states=states, model=model, response=response,
                            market=market, weather=points, slots=slots, stages=stages,
                            low=min_hz, high=upper, gate=gate, incumbent=incumbent, trace=trace,
                            initial=initial, result=result, locks=locks)
                        result['plan_id'] = entry['plan_id']
                    except Exception:
                        _LOGGER.exception('Could not capture local decision replay')
                        result['plan_id'] = f'unarchived-{int(now * 1_000_000)}'
                return result, entry

            def evaluate():
                if not heating:
                    result = plan_dhw(slots, states, now, model, gate, budget)
                    return finish(result, result, max_hz)
                default_offset = self.options.get('default_curve_offset', DEFAULT_OFFSET)
                try:
                    curve = calibrate_plant(states, now, model, response, daily, default_offset)
                except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                    _LOGGER.warning('Invalid historical pump calibration, using live readings', exc_info=True)
                    curve = calibrate_plant(states, now, model, response, None, default_offset)
                planned_slots, upper_hz = slots, max_hz
                ventilation = None
                minimum_slots = {}
                context = self.ventilation
                inlet = read_number(states, INLET, now)
                if inlet is not None and 5 <= inlet <= 40 and space_heat_runs:
                    flows = {round(preset_flow, 1) for _, preset_flow in PRESETS} if context else set()
                    if flow is not None and 50 <= flow <= 500:
                        flows.add(round(flow, 1))
                        model['_space_heat_flow'] = round(flow, 1)
                    performance = fit_cop_map(space_heat_runs, now)
                    tables = {}
                    for volume in sorted(flows):
                        budget.check_cancelled()
                        ceiling = preset_limit(None, volume) if context else max_hz
                        table = performance.table(volume, inlet, ceiling or max_hz)
                        if table:
                            tables[volume] = table
                    model['_space_heat_tables'] = tables
                    model['space_heat_observations'] = {
                        'runs': len(space_heat_runs),
                        'steady_periods': sum(run.steady for run in space_heat_runs),
                        'global_fit': performance.diagnostics(),
                        'supported_hz_by_airflow': {str(v): t.bands for v, t in tables.items()},
                        'local_hz_by_airflow': {str(v): t.local_bands for v, t in tables.items() if t.local_bands},
                        'steady_hz_by_airflow': {str(v): t.steady_bands for v, t in tables.items() if t.steady_bands}}
                ventilation_context = None
                if context and measured is not None:
                    inlet_known = inlet is not None and 8 <= inlet <= 35
                    ventilation_context = {**context, 'inlet': inlet if inlet_known else room,
                        'compare_presets': inlet_known, 'room': room, 'outside': measured,
                        'supply': current_supply or 35., 'actual_max_hz': max_hz, 'capacity_samples': samples}
                try:
                    daily_estimate, daily_reason = default_cost(ventilation_context, curve)
                except Exception:
                    daily_estimate = None
                    daily_reason = 'Default simulation failed'
                    _LOGGER.warning('Daily Default cost unavailable', exc_info=True)
                # All fan, inline and native-command alternatives share the
                # same unsplit market and post-horizon recovery conditions.
                model['_market'] = Market(slots, max_hz)
                if ventilation_context:
                    upper = model['frequency_reference_hz']
                    def compare(rows, comparison_budget):
                        return replay_plan(rows, states, now, model, response, min_hz, upper,
                                           self.command_not_before, comparison_budget, response.get('emitter'),
                                           width=1, strategy='flex')
                    try:
                        planned_slots, ventilation, minimum_slots = ventilation_slots(
                            slots, ventilation_context, now, self.command_not_before, model, min_hz,
                            preset_limit, compare, ReservedBudget(budget, 16.))
                    except (ValueError, RuntimeError) as err:
                        budget.check_cancelled()
                        ventilation = {'mode': 0, 'reason': f'Preset comparison unavailable. {err}'}
                    if planned_slots is not slots:
                        upper_hz = upper
                inline_reserve = 3. if can_plan_inline else 0.
                coast_reserve = 1. if minimum_slots else 0.
                search_budget = ReservedBudget(budget, inline_reserve + coast_reserve)
                search_budget.trace = trace
                result=joint_plan(planned_slots,states,now,model,response,min_hz,upper_hz,
                    command_not_before=gate,budget=search_budget,
                    emitter=response.get('emitter'),incumbent=incumbent,optimise_dispatch=True)
                initial = result
                stages.append({'slots': planned_slots})
                if minimum_slots:
                    initial_balance = result['planning'].get('heat_balance', {})
                    initial_dispatch = result['planning'].get('dispatch')
                    deadline = result['planning']['recovery_deadline']
                    for first_only in (False, True):
                        adjusted, ventilation = apply_coasting(planned_slots, ventilation, result, minimum_slots,
                                                              first_only=first_only)
                        if adjusted is planned_slots:
                            break
                        planned_slots = adjusted
                        replay_budget = ReservedBudget(budget, inline_reserve)
                        replay_budget.trace = trace
                        result = replay_plan(planned_slots, states, now, model, response, min_hz, upper_hz,
                            gate, replay_budget, response.get('emitter'),
                            width=1, strategy='previous', incumbent=result)
                        stages.append({'slots': planned_slots, 'expanded': result['planning']['expanded']})
                        # The fan changes heat loss and available output. Recompute
                        # from this replay, never from the optional inline trials.
                        limits = plan_limits([result], result['model'], now=now, deadline=deadline)
                        publish_recovery(result, limits, now)
                        if (updated := result['planning']['recovery_deadline']) is not None:
                            deadline = min(deadline, updated) if deadline is not None else updated
                        command = next((c for c in result['commands'] if not c['locked']), {})
                        result['planning']['heat_balance'] = {**initial_balance, 'reference_before_coast_ventilation': True,
                            'selected': {**result['heat_balance'], 'cost': result['model_cost'],
                                'first_command': {k: command[k] for k in ('start', 'offset', 'action') if k in command}}}
                        if initial_dispatch:
                            result['planning']['dispatch'] = {**initial_dispatch,
                                'replayed_cost_after_ventilation_sek': result['model_cost']}
                if ventilation is not None:
                    result['ventilation'] = ventilation
                result['inline_plan'] = None
                if can_plan_inline and budget.remaining() >= .35 and needs_inline_heat(result):
                    def replay(window_slots, kw):
                        return replay_plan(window_slots, states, now, {**model, 'auxiliary_limit_kw': kw},
                                           response, min_hz, upper_hz, self.command_not_before, budget,
                                           response.get('emitter'), width=1, strategy='previous', incumbent=result,
                                           assess_inline_comfort=True)
                    baseline = replay(planned_slots, 0.)
                    earliest = max(self.command_not_before, self.inline_used_until)
                    previous = self.result.get('inline_plan') or {}
                    due = any(earliest < w['start'] + START_GRACE and w['start'] <= now
                              for w in previous.get('windows', ()))
                    imminent = (compare_windows(planned_slots, baseline, now, earliest, requested_kw, replay, budget,
                                                preferred=previous) if due else None)
                    result['inline_plan'] = imminent or compare_windows(
                        planned_slots, baseline, now, earliest, requested_kw, replay, budget)
                if daily_estimate and result.get('horizon_end') == day_end:
                    # For identical endpoints use the selected plan's common recovery
                    # conditions, independent of Default's last ventilation setting.
                    endpoint = result['planning']
                    daily_estimate['recovery'].update(price=endpoint['terminal_market_price'],
                        space_cop=endpoint['terminal_space_cop'], tank_cop=endpoint['terminal_water_cop'])
                result['daily_default_cost'] = daily_estimate
                result['daily_default_reason'] = daily_reason
                if point := prediction(result):
                    result['planning']['response_prediction'] = point
                result.pop('_command_slices', None)
                return finish(result, initial, upper_hz)
            try:
                result, self.replay_entry = await self.hass.async_add_executor_job(evaluate)
            finally:
                # Cancelling an asyncio executor future cannot stop its thread.
                # The worker observes this flag at each search expansion.
                budget.cancelled.set()
            self.retry_after=min(900,max(60,result.get('horizon_end',now+900)-now-30))
            _, tomorrow_end = day_bounds(day_end, zone)
            journal_hz = (measured_hz if measured_hz is not None and now - running.last_reported.timestamp() <= 300.
                          else None)
            today_price = window_price(market, day_start, day_end, min_coverage=1.)
            today_rates = ([row['price'] for row in market if row['start'] < day_end and row['end'] > day_start]
                           if today_price is not None else [])
            journal_context = {
                'outside_c': measured, 'compressor_hz': journal_hz,
                'available_hz': model['frequency_reference_hz'],
                'priority': priority.state if fresh(priority, now) else None,
                'defrosting': defrosting(states, now),
                'current_price': next((row['price'] for row in market if row['start'] <= now < row['end']), None),
                'today_price': today_price,
                'today_low_price': min(today_rates, default=None),
                'today_high_price': max(today_rates, default=None),
                'tomorrow_price': (window_price(market, day_end, tomorrow_end, min_coverage=1.)
                                   if not unpublished else None),
            }
            self.result={**result,'generated_at':now,'weather_entity':weather_id, 'local_weather':local_weather,
                         'tomorrow_unavailable':unpublished,'currency':'SEK',
                         'initial_room':room,'initial_water':tank,'learning':self.learning,
                         'journal_context': journal_context,
                         'price_basis':'Source Nord Pool prices; no extra VAT/add-ons applied.'}
        except Exception as err:
            self.retry_after=120
            # Clear previous recommendations on any source/model failure.
            self.result={'status':'Waiting for forecast','message':str(err),'steps':[], 'generated_at':now,
                         'space_heating_enabled': heating}
        return self.result
