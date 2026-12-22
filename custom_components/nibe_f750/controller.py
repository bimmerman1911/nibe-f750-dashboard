"""Persistent, serialized controller using HA's built-in myUplink setters."""
import asyncio
from copy import copy
from datetime import datetime, timedelta
import logging
import time
from types import SimpleNamespace

from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from .adaptive import ThermalLearner
from .room_validation import RoomValidation
from .building import BuildingModel, backfill as backfill_building, reading as building_reading
from .offset import OffsetLearner
from .accounting import Accounting
from .degree_recovery import DegreeMinuteRecovery
from . import evidence, pump_validation
from .predictive import DEFAULTS, active_compressor_heat
from .supervisor import dhw_request, request as adaptive_request
from .engine import (restore_dhw, calculate, fresh, heating_switch_writes, number, primary_target_settling,
                     offset_levels, room_setpoints, setting_writes, C1, C2, DHW, HEATING_OFF_OFFSET,
                     SUPPLY, REQUIRED, PRIORITY, ROOM1, ROOM2, TELEMETRY)
from .inline import CAP_ENTITY, START_GRACE, WRITE_INTERVAL, power_option, supports_window
from .plan_journal import PlanJournal
from .plan_costs import day_bounds
from .ventilation import (FAN_SPEED, MINIMUM_MODE, MODE_DATAPOINT, NATIVE_PERIOD, VentilationHistory,
                          backfill as backfill_ventilation, hourly_choice, lease_end, native_expiry,
                          observed_mode, owned_preset, requested_mode)

_LOGGER = logging.getLogger(__name__)
DOMAIN = 'nibe_f750'
VENTILATION_ACTION = 'myuplink.set_datapoint'


def _reported_after(state, requested, now):
    """Compare at the microsecond resolution of Home Assistant datetimes."""
    return (fresh(state, now)
            and round(requested, 6) < state.last_reported.timestamp() <= round(now, 6))


class Controller:
    def __init__(self, hass, clock=time.time, predictor=None):
        self.hass = hass
        self.clock = clock
        self.store = Store(hass, 1, DOMAIN + '.control')
        self.forecast_store = Store(hass, 1, DOMAIN + '.predictions')
        self.replay_store = Store(hass, 1, DOMAIN + '.replays')
        self.replays = evidence.History()
        self._attempts = []
        self._blocked = None
        self.learning_store = Store(hass, 1, DOMAIN + '.learning')
        self.accounting_store = Store(hass, 1, DOMAIN + '.accounting')
        self.accounting = Accounting(getattr(getattr(hass,'config',None),'time_zone','Europe/Stockholm'),
                                     getattr(predictor, 'options', {}).get('ventilation_fan_power_w', 140.))
        self.costs = {}
        self.last_accounting_save = 0
        self.air_history_task = None
        self.history_task = None
        self.last_daily_backfill = self.clock()
        self.building_history_task = None
        self.ventilation_history_task = None
        self.ventilation = VentilationHistory()
        self.ventilation_state = None
        self.data = {'enabled': True, 'last_cycle': 0, 'last_attempt': 0, 'c1_direction':0., 'c1_changed':0., 'release_dhw':False,'dhw_morning_pending':False,'dhw_morning_completed_date':None}
        self.status = 'Starting'
        self.targets = []
        self.telemetry = {}
        self.short_since = None
        self.lock = asyncio.Lock()
        self.listeners = set()
        self.stopping = False
        self.unsubscribe = None
        self.last_sample = 0
        self.write_failed = False
        self.predictor = predictor
        self.journal = (PlanJournal(hass, self.accounting.zone, self.notify)
                        if predictor and hasattr(hass, 'async_create_background_task') else None)
        self.forecast = {}
        self.prediction_log = []
        self.room_checks = RoomValidation()
        self.last_prediction = None
        self.decision_log = []
        options = getattr(predictor, 'options', {})
        # The native offset response uses its existing nominal units. The
        # room learner takes estimated space heat in physical kW.
        self.native_heat_kw = options.get('compressor_heat_kw', DEFAULTS['compressor_heat_kw'])
        self.thermal_options = {**options, 'compressor_heat_kw': active_compressor_heat(options)}
        self.learner = ThermalLearner(self.thermal_options)
        self.building = BuildingModel(str(self.accounting.zone), self.thermal_options)
        self.saved_learning_revision = 0
        self.offset_learner = OffsetLearner()
        self.offset_store = Store(hass,1,DOMAIN+'.offset_response')
        self.control = {'mode':'Thermostat fallback','reason':'Waiting for prices and weather.'}
        self.inline_active_until = None
        self.inline_cap_available = False
        self.data['inline_restore'] = False
        self.data['inline_close_not_before'] = None
        self.data['inline_zero_requested'] = None
        self.data['inline_used_until'] = 0.
        self.data['inline_heat_allowed'] = False
        self.data['space_heating_enabled'] = True
        self.data['heating_resume'] = {}
        self.degree_recovery = DegreeMinuteRecovery()
        self.data['degree_minute_recovery'] = None
        self.data['ventilation_lease'] = {}

    async def async_start(self):
        self.accounting.restore(await self.accounting_store.async_load())
        self.offset_learner.restore(await self.offset_store.async_load())
        learning = await self.learning_store.async_load()
        if learning and not self.learner.restore(learning, self.native_heat_kw):
            _LOGGER.warning('Invalid adaptive model data; restarting learning from initial parameters')
        self.building.restore((learning or {}).get('building'))
        self.ventilation.restore((learning or {}).get('ventilation'))
        if self.predictor:
            history = await self.forecast_store.async_load() or {}
            self.prediction_log = history.get('records', [])[-192:]
            self.room_checks.restore(history.get('room_checks', []))
            self.decision_log = history.get('decisions', [])[-512:]
            try:
                self.replays.restore(await self.replay_store.async_load())
            except Exception:
                _LOGGER.exception('Could not load local replay archive')
        restored = await self.store.async_load()
        if restored:
            self.data.update({k: restored[k] for k in self.data if k in restored})
            if 'release_dhw' not in restored and not self.data['enabled']:
                self.data['release_dhw'] = True
        # Reject corrupt persistent gates rather than silently resetting a budget.
        if type(self.data['enabled']) is not bool or type(self.data['release_dhw']) is not bool or any(number(self.data[k]) is None for k in ('last_cycle', 'last_attempt','c1_direction','c1_changed')) or self.data['c1_direction'] not in (-1.,0.,1.) or self.data['c1_changed']<0:
            raise ValueError('Invalid persisted controller state')
        if restored and 'inline_heat_allowed' not in restored:
            # An enabled default in an installation that never configured an
            # approval phone did not previously grant inline heat permission.
            had_inline_switch = bool(getattr(self.predictor, 'options', {}).get('inline_notify_service'))
            self.data['inline_heat_allowed'] = had_inline_switch and restored.get('inline_requests_enabled') is True
        self.data['inline_heat_allowed'] = self.data['inline_heat_allowed'] is True
        self.data['space_heating_enabled'] = self.data['space_heating_enabled'] is not False
        pending = self.data['heating_resume']
        self.data['heating_resume'] = {
            entity: number(pending[entity]) for entity in (C1, C2)
            if self.data['space_heating_enabled'] and isinstance(pending, dict)
            and number(pending.get(entity)) is not None
        }
        # Older stores only had the shared gate. Snapshot it before any
        # manual offsets can move it, without reviving an active window.
        if self.data['inline_restore']:
            reserved = number(self.data['inline_close_not_before'])
            self.data['inline_close_not_before'] = reserved if reserved and reserved > 0 else self._batch_not_before()
            requested = number(self.data['inline_zero_requested'])
            self.data['inline_zero_requested'] = requested if requested and 0 < requested <= float(self.data['last_attempt']) else None
        self.data['inline_used_until'] = number(self.data['inline_used_until']) or 0.
        if not isinstance(self.data['ventilation_lease'], dict):
            self.data['ventilation_lease'] = {}
        self.degree_recovery.restore(self.data['degree_minute_recovery'])
        self.unsubscribe = async_track_time_interval(self.hass, self.async_tick, timedelta(minutes=1))
        if self.journal:
            self.journal.start()
        await self.async_tick()
        if (not self.building.history_checked and 'recorder' in getattr(getattr(self.hass, 'config', None), 'components', set())
                and hasattr(self.hass, 'async_create_background_task')):
            self.building_history_task = self.hass.async_create_background_task(
                self.async_backfill_building(), 'NIBE overnight heat and defrost history')
        if (self.predictor and self.hass.services.has_service('myuplink', 'set_datapoint')
                and not self.ventilation.history_checked
                and 'recorder' in getattr(getattr(self.hass, 'config', None), 'components', set())
                and hasattr(self.hass, 'async_create_background_task')):
            self.ventilation_history_task = self.hass.async_create_background_task(
                self.async_backfill_ventilation(), 'NIBE ventilation performance history')
        if ((not self.offset_learner.air_limit.observations or not self.offset_learner.air_limit.last_airflow) and 'recorder' in getattr(getattr(self.hass,'config',None),'components',set()) and hasattr(self.hass,'async_create_background_task')):
            self.air_history_task=self.hass.async_create_background_task(self.async_backfill_air_limit(),'NIBE evaporator calibration history')
        if ('recorder' in getattr(getattr(self.hass,'config',None),'components',set())
                and hasattr(self.hass,'async_create_background_task')):
            now = self.clock()
            self.last_daily_backfill = now
            if not self.accounting.history_checked:
                cutoff=min([self.accounting.previous['time'] if self.accounting.previous else now]+[r.get('observed_start',t) for t,r in self.accounting.bins.items() if r.get('seconds')])
                self.history_task=self.hass.async_create_background_task(self.async_backfill_accounting(cutoff),'NIBE electricity history')
            elif self.predictor:
                self.history_task=self.hass.async_create_background_task(
                    self.async_backfill_accounting(now, daily_only=True), 'NIBE reference history for today')

    async def async_backfill_air_limit(self):
        try:
            from .air_limit import backfill,AirLimit
            data=await backfill(self.hass,self.clock())
            restored=AirLimit()
            if not restored.restore(data):return
            async with self.lock:
                if self.stopping:return
                live=self.offset_learner.air_limit
                unique={int(r['time']//600):r for r in restored.observations+live.observations}
                live.observations=sorted(unique.values(),key=lambda r:r['time'])[-9:]
                for row in restored.plateaus.values():
                    if 0 <= self.clock() - row['time'] <= 86400:
                        live.remember_plateau(row, self.clock())
                for row in restored.flows.values():
                    live.remember_flow(row)
                await self.offset_store.async_save(self.offset_learner.dump())
                if self.predictor:self.predictor.last_refresh=None
                self.notify()
        except Exception:
            _LOGGER.exception('Evaporator history unavailable; calibration continues from live observations')

    async def async_backfill_building(self):
        building = self.building
        try:
            history = await backfill_building(self.hass, self.clock(), str(building.zone))
            async with self.lock:
                if self.stopping or self.building is not building:
                    return
                building.merge(history)
                await self._save_learning()
                if self.predictor:
                    self.predictor.last_refresh = None
                self.notify()
        except Exception:
            _LOGGER.exception('Building heat history unavailable; learning continues from live observations')

    async def _save_learning(self):
        await self.learning_store.async_save({**self.learner.dump(), 'building': self.building.dump(),
                                              'ventilation': self.ventilation.dump()})
        self.building.frost.dirty = False

    def _house_parameters(self, now):
        fit = self.building.heat_balance
        model = {**self.learner.parameters(), **fit.parameters()}
        # Match the inventory to the validated lag even during warm-up.
        bank = next(b for b in self.learner.banks if b['lag'] == fit.heating_lag_hours)
        model['initial_heat_kw'] = bank['heat']
        validated = self.room_checks.summary(now, fit.parameters())
        provisional = (fit.validation or {}).get('provisional_margin_c', 0.)
        if not isinstance(provisional, (int, float)) or not 0 <= provisional <= .25:
            provisional = 0.
        model['room_recovery_margin_c'] = max(provisional, validated['recovery_margin_c'])
        feedback = self.room_checks.gain_feedback(now, fit.parameters(), self.building.zone)
        profile = self.building.background(now, feedback)
        model['background_gain_kw'] = [row['gain_kw'] for row in profile]
        return model

    def learning_diagnostics(self):
        diagnostics = self.learner.diagnostics()
        diagnostics['model'] = self._house_parameters(self.clock())
        diagnostics['bank_training_error_c'] = diagnostics.pop('response_error_c')
        diagnostics['night_validation'] = self.building.heat_balance.validation
        feedback = self.room_checks.gain_feedback(self.clock(), self.building.heat_balance.parameters(),
                                                  self.building.zone)
        diagnostics['background_heat'] = self.building.background(self.clock(), feedback)
        hourly = self.room_checks.summary(self.clock(), self.building.heat_balance.parameters())['horizons']['1h']
        count = sum(row['reports'] for row in hourly.values())
        diagnostics['response_error_c'] = (round(sum(row['reports'] * (row['mae_c'] or 0.) for row in hourly.values())
                                                  / count, 4) if count else None)
        return diagnostics

    async def async_backfill_ventilation(self):
        learning = self.ventilation
        try:
            history = await backfill_ventilation(self.hass, self.clock())
            async with self.lock:
                if not self.stopping and self.ventilation is learning:
                    learning.merge(history)
                    await self._save_learning()
                    self.predictor.last_refresh = None
                    self.notify()
        except Exception:
            _LOGGER.exception('Ventilation history unavailable; learning from live readings')

    def _ventilation_device(self):
        if not self.hass.services.has_service('myuplink', 'set_datapoint'):
            return None
        from homeassistant.helpers import entity_registry as er
        entry = er.async_get(self.hass).async_get(FAN_SPEED)
        return entry.device_id if entry and entry.platform == 'myuplink' else None

    async def async_backfill_accounting(self, cutoff, daily_only=False):
        try:
            from .history import backfill
            model = {**self.learner.prior, **self._house_parameters(self.clock()),
                     'ventilation_fan_power_w': self.accounting.fan_max_w}
            zone = str(self.accounting.zone)
            restored = await backfill(self.hass, cutoff, zone, model, now=self.clock(), daily_only=daily_only)
            today = restored
            if not daily_only and self.predictor:
                today = await backfill(self.hass, self.clock(), zone, model, daily_only=True)
            async with self.lock:
                if self.stopping:
                    return
                if daily_only:
                    self.accounting.merge_day(today)
                else:
                    self.accounting.merge_history(restored,cutoff)
                    if today is not restored:
                        self.accounting.merge_day(today)
                if self.predictor:
                    self.predictor.last_refresh = None
                self.costs=self.accounting.view(self.clock())
                await self.accounting_store.async_save(self.accounting.dump())
                self.notify()
        except Exception:
            _LOGGER.exception('Recorder backfill unavailable; recording new electricity history normally')

    def daily_cost(self):
        active = self.data['enabled'] and self.status == 'Running' and self.control.get('mode') == 'Adaptive'
        return self.accounting.daily_cost(self.clock(), self.forecast, active, self.inline_heat_allowed)

    def _recover_daily_usage(self, now):
        if (not self.predictor or now - self.last_daily_backfill < 1800
                or (self.history_task and not self.history_task.done())
                or 'recorder' not in getattr(getattr(self.hass, 'config', None), 'components', set())
                or not hasattr(self.hass, 'async_create_background_task')):
            return
        start, _ = day_bounds(now, self.accounting.zone)
        _, covered = self.accounting.recorded_today(start, now)
        anchor = self.accounting.daily_reference.anchor
        if covered >= now - start - 1. and anchor and anchor['time'] <= start:
            return
        self.last_daily_backfill = now
        self.history_task = self.hass.async_create_background_task(
            self.async_backfill_accounting(now, daily_only=True), 'NIBE reference history for today')

    def notify(self):
        for callback in tuple(self.listeners):
            callback()

    async def async_enable(self, enabled):
        # Apply pause immediately, including between writes in an active batch.
        self.data['enabled'] = enabled
        self.data['release_dhw'] = not enabled
        async with self.lock:
            if not enabled:
                self.inline_active_until = None
                if self.degree_recovery.finish('Paused', self.clock()):
                    self.data['degree_minute_recovery'] = self.degree_recovery.event
            await self.store.async_save(dict(self.data))
        await self.async_tick()

    @property
    def inline_heat_allowed(self):
        return self.data['enabled'] and self.data['inline_heat_allowed'] and not self.stopping

    async def async_enable_inline_heat(self, enabled):
        if not enabled:
            self.data['inline_heat_allowed'] = False
        async with self.lock:
            self.data['inline_heat_allowed'] = enabled
            if not enabled:
                self.inline_active_until = None
            elif self.predictor:
                self.predictor.last_refresh = None
            await self.store.async_save(dict(self.data))
            self.control['inline_heat'] = self._inline_status()
            self.notify()
        await self.async_tick()

    async def async_enable_space_heating(self, enabled):
        async with self.lock:
            if self.data['space_heating_enabled'] != enabled:
                # Save both intents before looking up entities or attempting
                # either write. Turning heating off supersedes any retry.
                changes = {'space_heating_enabled': enabled, 'c1_direction': 0., 'c1_changed': 0.,
                           'heating_resume': dict.fromkeys((C1, C2), self.clock()) if enabled else {}}
                recovery = copy(self.degree_recovery)
                if not enabled and recovery.finish('Space heating off', self.clock()):
                    changes['degree_minute_recovery'] = recovery.event
                await self.store.async_save({**self.data, **changes})
                self.data.update(changes)
                self.degree_recovery = recovery
                self.short_since = None
                if not enabled:
                    self.inline_active_until = None
                self.forecast = {}
                if self.predictor:
                    self.predictor.result = {}
                    self.predictor.last_refresh = None
                if (self.data['enabled'] and not self.stopping
                        and not self.hass.services.has_service('script', 'nibe_smart_control_cycle')):
                    now, states = self._capture_readings()
                    result = None
                    if enabled:
                        result = calculate(states, now, dt_util.now().hour,
                            options=getattr(self.predictor, 'options', {}), response=self.offset_learner.parameters(),
                            compressor_heat_kw=self.native_heat_kw, temporary_heat=self.learner.temporary_heat.profile(now),
                            resuming=self.data['heating_resume'])
                    # Send the selected offsets even if myUplink is still
                    # reporting values from before the previous toggle.
                    writes = heating_switch_writes(states, now, enabled, result=result, force=True)
                    if writes:
                        self.control.update(space_heating_enabled=enabled,
                                            reason='Space heating switched on' if enabled else 'Space heating switched off',
                                            pending_writes=[{'entity': e, 'requested': v} for e, v in writes])
                        await self._write_settings(now, states, writes)
                self.notify()
        await self.async_tick()

    async def _confirm_heating_resume(self, states, now):
        """Retire each shutdown override only on a later live curve reading."""
        pending = self.data['heating_resume']
        if not pending:
            return
        remaining = dict(pending)
        for entity, requested in pending.items():
            state = states.get(entity)
            if not _reported_after(state, requested, now):
                continue
            value = number(state.state)
            if value != HEATING_OFF_OFFSET and value in offset_levels(state):
                del remaining[entity]
        if remaining != pending:
            await self.store.async_save({**self.data, 'heating_resume': remaining})
            self.data['heating_resume'] = remaining

    async def async_reset_learning(self):
        async with self.lock:
            self.learner = ThermalLearner(self.thermal_options)
            self.building = BuildingModel(str(self.accounting.zone), self.thermal_options)
            self.building.history_checked = True
            self.ventilation = VentilationHistory()
            self.ventilation.history_checked = True
            self.room_checks = RoomValidation()
            await self._save_predictions()
            await self._save_learning()
            self.saved_learning_revision = 0
            self.offset_learner = OffsetLearner()
            await self.offset_store.async_save(self.offset_learner.dump())
            if self.predictor:
                self.predictor.last_refresh = None
        await self.async_tick()

    async def async_stop(self):
        self.stopping = True
        if self.journal:
            await self.journal.async_stop()
        if self.ventilation_history_task and not self.ventilation_history_task.done():
            self.ventilation_history_task.cancel()
            try:
                await self.ventilation_history_task
            except asyncio.CancelledError:
                pass
        if self.building_history_task and not self.building_history_task.done():
            self.building_history_task.cancel()
            try:
                await self.building_history_task
            except asyncio.CancelledError:
                pass
        if self.air_history_task and not self.air_history_task.done():
            self.air_history_task.cancel()
            try:await self.air_history_task
            except asyncio.CancelledError:pass
        if self.history_task and not self.history_task.done():
            self.history_task.cancel()
            try:
                await self.history_task
            except asyncio.CancelledError:
                pass
        if self.unsubscribe:
            self.unsubscribe()
        async with self.lock:
            await self.store.async_save(dict(self.data))
            await self.accounting_store.async_save(self.accounting.dump())
            if self.replays.plans or self.room_checks.records:
                await self._save_predictions()

    async def async_tick(self, _now=None):
        if self.stopping or self.lock.locked():
            return
        async with self.lock:
            self._attempts = []
            self._blocked = None
            try:
                await self._cycle()
            except Exception:
                self.status = 'Controller error'
                _LOGGER.exception('NIBE controller cycle failed; no immediate retry')
            finally:
                active = (self.data['enabled'] and self.status == 'Running'
                          and self.control.get('mode') == 'Adaptive')
                if active and self.data['space_heating_enabled']:
                    try:
                        self.room_checks.capture(self.forecast)
                    except (KeyError, TypeError, ValueError):
                        _LOGGER.warning('Could not retain indoor forecast', exc_info=True)
                if self.forecast.get('plan_id'):
                    try:
                        await self._save_replay()
                    except Exception:
                        _LOGGER.exception('Could not save local plan evidence')
                if self.room_checks.dirty:
                    await self._save_predictions()
                if self.journal:
                    self.journal.capture(self.forecast, active, self.inline_heat_allowed)
                self.notify()

    async def _save_replay(self):
        entry = getattr(self.predictor, 'replay_entry', None)
        if not self.prediction_log:
            return
        row = self.prediction_log[-1]
        if row.get('plan_id') != self.forecast['plan_id']:
            return
        changed = evidence.decision(row, self.clock(), self.status, self.control, self._attempts, self._blocked)
        if changed:
            await self._save_predictions()
        if entry and entry['plan_id'] == self.forecast['plan_id'] and self.replays.add(entry):
            try:
                await self.replay_store.async_save(self.replays.dump())
            except Exception:
                self.replays.plans.pop(entry['plan_id'], None)
                raise

    async def _save_predictions(self):
        try:
            await self.forecast_store.async_save({'records':self.prediction_log, 'decisions':self.decision_log,
                                                  'room_checks': self.room_checks.records})
            self.room_checks.dirty = False
        except Exception:
            _LOGGER.exception('Could not save adaptive decision history')

    def _capture_readings(self):
        """Pair the cycle time with readings insulated from later HA reports."""
        now = self.clock()
        # HA updates last_reported in place when a poll repeats a reading.
        return now, {
            state.entity_id: SimpleNamespace(
                entity_id=state.entity_id, state=state.state, attributes=state.attributes,
                last_reported=state.last_reported, last_changed=getattr(state, 'last_changed', None))
            for state in self.hass.states.async_all()
        }

    async def _cycle(self):
        now, states = self._capture_readings()
        if self.prediction_log:
            evidence.observe(self.prediction_log[-1], states, now)
            try:
                pump_validation.observe(self.prediction_log, states, now)
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning('Could not validate a previous pump prediction', exc_info=True)
        if self.hass.services.has_service('script', 'nibe_smart_control_cycle'):
            self.status = 'Legacy backend detected'
            return
        options = getattr(self.predictor, 'options', {}) if self.predictor else {}
        heating = self.data['space_heating_enabled']
        ventilation_enabled = bool(heating and self.predictor and options.get('ventilation_enabled', False))
        lease = self.data['ventilation_lease']
        device = self._ventilation_device() if self.predictor or lease else None
        if lease and lease.get('device') != device and device:
            self.data['ventilation_lease'] = lease = {}
        fan_mode = observed_mode(states, now) if device else None
        fan_until = lease_end(lease, now)
        held = fan_until > now and fan_mode == lease.get('mode')
        fan_managed = fan_mode == 0 or owned_preset(fan_mode, lease, now)
        ventilation_state = (device, fan_mode, held, self.data['enabled'])
        if self.predictor and ventilation_state != self.ventilation_state:
            self.ventilation_state = ventilation_state
            self.predictor.last_refresh = None
        if ventilation_enabled and device and fan_managed and not held and self.data['enabled']:
            preview = self.forecast.get('ventilation', {})
            preview_start = number(preview.get('start'))
            if (preview_start is not None and self._write_window_open(now)
                    and self.forecast.get('generated_at', now) < preview_start <= now):
                self.predictor.last_refresh = None
        bounds = {k: options.get(k, DEFAULTS[k]) for k in ('room_min_c', 'room_max_c')}
        bounds['room_target_c'], bounds['room2_target_c'] = room_setpoints(options)
        if heating and self.degree_recovery.observe(
                states, now, self.data['enabled'], self.control.get('action'), bounds['room_max_c'],
                options.get('compressor_max_supply_diff_c', DEFAULTS['compressor_max_supply_diff_c'])):
            self.data['degree_minute_recovery'] = self.degree_recovery.event
            await self.store.async_save(dict(self.data))
            if self.predictor and not self.degree_recovery.active:
                self.predictor.last_refresh = None
        hold_inline_writes = await self._inline_tick(states, now, allow_start=False)
        if now-self.last_sample >= 300:
            self.telemetry = {e: {'value': states[e].state if e in states else 'unknown',
                'unit': states[e].attributes.get('unit_of_measurement') if e in states else None,
                'reported_at': states[e].last_reported.isoformat() if e in states else None} for e in TELEMETRY}
            self.last_sample = now
        measured_heat = None
        try:
            self.building.frost.observe(states, now)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            self.building.frost.outlook = None
            _LOGGER.warning('Defrost observation unavailable', exc_info=True)
        try:
            temporary_before = self.learner.temporary_heat.active
            air_limit = self.offset_learner.air_limit
            measured_heat = building_reading(states, now, air_limit=air_limit)
            self.learner.update(states, now, dt_util.now().hour,
                                observed_heat_kw=measured_heat.heat if measured_heat else None,
                                require_measured_heat=measured_heat is not None)
            building_revision = self.building.revision
            self.building.observe(measured_heat, self.learner.temporary_heat.learning_hold)
            ventilation_revision = self.ventilation.revision
            if device:
                self.ventilation.observe(states, now, self.learner.temporary_heat.learning_hold, air_limit=air_limit)
            if self.predictor and self.building.revision != building_revision:
                self.predictor.last_refresh = None
            if self.predictor and temporary_before != self.learner.temporary_heat.active:
                self.predictor.last_refresh = None
            revision=self.offset_learner.revision
            self.offset_learner.update(states,now,self.native_heat_kw,
                                       learn_emitter=not self.learner.temporary_heat.learning_hold)
            if revision!=self.offset_learner.revision:
                await self.offset_store.async_save(self.offset_learner.dump())
            if (self.building.frost.dirty or self.learner.revision != self.saved_learning_revision or self.building.revision != building_revision
                    or self.ventilation.revision != ventilation_revision):
                await self._save_learning()
                self.saved_learning_revision = self.learner.revision
        except Exception:
            _LOGGER.exception('Adaptive learning update failed; retaining the last working model')
        try:
            self.room_checks.observe(states, now, measured_heat, any(self.learner.temporary_heat.active),
                                     heating and self.data['enabled'])
        except (KeyError, IndexError, TypeError, ValueError):
            _LOGGER.warning('Could not check earlier indoor forecasts', exc_info=True)
        await self._observe_morning_completion(states,now)
        day_reference = None
        learned = building = None
        try:
            learned = self._house_parameters(now)
            building = self.building.estimate(now)
            stored = building.get('stored_heat_kw')
            self.accounting.daily_reference.observe(
                states, now, self.accounting.zone,
                stored_heat_kw=stored if stored is not None else learned['initial_heat_kw'],
                temporary_heat=learned['temporary_heat'])
            if self.predictor:
                day_reference = self.accounting.daily_reference.snapshot(defrost_cycles=self.building.frost.cycles)
        except Exception:
            _LOGGER.exception('Could not prepare daily reference history')
        if self.predictor:
            try:
                if learned is None or building is None:
                    raise ValueError('Missing thermal model for this forecast')
                self.predictor.adaptive_model = {**learned, 'building_heat_loss': building,'c1_direction':self.data['c1_direction'],'c1_changed':self.data['c1_changed'],'dhw_morning_pending':self.data['dhw_morning_pending'],'dhw_morning_completed':self._morning_completed(now)}
                self.predictor.learning = self.learning_diagnostics()
                self.predictor.defrost_observation = (now, self.building.frost.outlook)
                self.predictor.offset_response = self.offset_learner.parameters()
                self.predictor.air_limit = self.offset_learner.air_limit
                next_inline = self._next_inline_window(now)
                self.predictor.inline_used_until = self.data['inline_used_until']
                self.predictor.inline_heat_allowed = self.inline_heat_allowed
                self.predictor.space_heating_enabled = heating
                self.predictor.day_reference = day_reference
                if next_inline and now >= next_inline['start'] and self.forecast.get('generated_at', 0) < next_inline['start']:
                    self.predictor.last_refresh = None
                self.predictor.command_not_before = self._command_not_before(now)
                self.predictor.locks = {k: self.data[k] for k in ('enabled', 'space_heating_enabled',
                    'last_attempt', 'last_cycle', 'c1_direction', 'c1_changed', 'inline_restore',
                    'inline_close_not_before', 'inline_zero_requested', 'heating_resume', 'degree_minute_recovery')}
                self.predictor.locks.update(fan_mode=fan_mode, fan_until=fan_until, fan_managed=fan_managed)
                self.predictor.ventilation = {'runs': tuple(self.ventilation.runs), 'active_mode': fan_mode,
                    'until': fan_until if held else 0., 'native_expires_at': native_expiry(lease, now),
                    'options': options} if ventilation_enabled and self.data['enabled'] and device and fan_managed else None
                self.forecast = await asyncio.wait_for(self.predictor.async_update(states, now), timeout=30)
                generated = self.forecast.get('generated_at')
                if generated is not None and generated != self.last_prediction:
                    self.accounting.forecast(self.forecast,now,self.inline_heat_allowed)
                    self.last_prediction = generated
                    record={k:self.forecast.get(k) for k in ('plan_id','generated_at','status','message','initial_room','initial_water')}
                    if check := self.forecast.get('planning', {}).get('response_prediction'):
                        record['outcomes'] = {'pump_response': dict(check)}
                    steps=self.forecast.get('steps', [])
                    record['predictions']=[{k:s[k] for k in ('end','room','water','action','hz','inline_kw')} for s in steps]
                    record['observed']={e:states[e].state if e in states else None for e in
                        ('sensor.ovanvaning_temperature','sensor.nedervaning_temperature','sensor.vp_priority',
                         'sensor.vp_current_compressor_frequency','sensor.vp_power_internal_add_heat')}
                    self.prediction_log=(self.prediction_log+[record])[-192:]
                    if not record['plan_id']:
                        await self._save_predictions()
            except Exception:
                # Forecast/storage problems must not interrupt the running thermostat.
                self.forecast={'status':'Forecast unavailable','message':'See integration logs.','steps':[],
                               'space_heating_enabled': heating}
                self.predictor.result = self.forecast
                self.predictor.retry_after = 120
                _LOGGER.exception('NIBE forecast evaluation failed')
        try:
            self.accounting.observe(states,now,
                {**self.learner.prior, **self._house_parameters(now)}, self.forecast,
                measured_heat=measured_heat)
            self._recover_daily_usage(now)
            if now-self.last_accounting_save>=300:
                self.costs=self.accounting.view(now)
                await self.accounting_store.async_save(self.accounting.dump())
                self.last_accounting_save=now
        except Exception:
            _LOGGER.exception('Could not update local electricity history')
        # Source retrieval may await I/O: use current readings for live control.
        now, states = self._capture_readings()
        # Entity registry/restored states can outlive the YAML package. The
        # script-specific service exists only while the old writer is loaded.
        if self.hass.services.has_service('script', 'nibe_smart_control_cycle'):
            self.status = 'Legacy backend detected'
            return
        # Planning can straddle a close deadline or a myUplink report.
        # Recheck closure first, never open a new window on a recovery tick.
        if await self._inline_tick(states, now, allow_start=not hold_inline_writes):
            self._blocked = 'Inline heater reservation'
            return
        water = heating and all(fresh(states.get(e), now) for e in (SUPPLY, REQUIRED, PRIORITY))
        short = water and states[PRIORITY].state == 'Heating' and number(states[SUPPLY].state) is not None and number(states[REQUIRED].state) is not None and float(states[SUPPLY].state) < float(states[REQUIRED].state)-2
        if short:
            if self.short_since is None:
                self.short_since = now
        else:
            self.short_since = None
        recovery_offset = None
        if not self.data['enabled']:
            native_dhw = states.get('select.vp_comfort_mode')
            if self.data['release_dhw'] and native_dhw and native_dhw.state in ('Normal','Lux'):
                self.data['release_dhw'] = False
                await self.store.async_save(dict(self.data))
            self.status = 'Paused'
            self.control = {'mode':'Paused','dhw':'Normal','dhw_action':'Restoring Normal' if self.data['release_dhw'] and restore_dhw(states) else 'Native/manual',
                            'reason':'Restoring Normal hot-water operation.' if self.data['release_dhw'] else 'Paused; hot water is under native/manual control.'}
            result = {'targets':self.targets, 'writes':restore_dhw(states) if self.data['release_dhw'] else []}
        elif not heating:
            model = {**DEFAULTS, **{k: v for k, v in options.items() if k in DEFAULTS},
                     **self.learner.parameters(), **self.forecast.get('model', {}),
                     'timezone': str(self.accounting.zone),
                     'dhw_morning_pending': self.data['dhw_morning_pending'],
                     'dhw_morning_completed': self._morning_completed(now)}
            chosen = dhw_request(self.forecast, states, now, model)
            if chosen and chosen['dhw_morning_override'] != self.data['dhw_morning_pending']:
                self.data['dhw_morning_pending'] = chosen['dhw_morning_override']
                await self.store.async_save(dict(self.data))
            offsets = heating_switch_writes(states, now, False)
            water_writes = (setting_writes(states, [(DHW, chosen['dhw'])]) if chosen and chosen['mode'] == 'Adaptive'
                            else restore_dhw(states))
            self.status = 'Write failed' if self.write_failed else 'Running'
            self.targets = []
            self.control = {'mode': 'Hot-water fallback', **(chosen or {}),
                            'reason': 'Space heating off',
                            'offset_c1': HEATING_OFF_OFFSET, 'offset_c2': HEATING_OFF_OFFSET}
            result = {'targets': [], 'writes': offsets + water_writes}
        else:
            await self._confirm_heating_resume(states, now)
            resuming = self.data['heating_resume']
            chosen = adaptive_request(self.forecast,states,now,{**self.forecast.get('model',{}),'dhw_morning_pending':self.data['dhw_morning_pending'],'dhw_morning_completed':self._morning_completed(now)}) if self.forecast.get('steps') else None
            if chosen is not None and chosen['dhw_morning_override']!=self.data['dhw_morning_pending']:
                self.data['dhw_morning_pending']=chosen['dhw_morning_override']
                await self.store.async_save(dict(self.data))
            fallback_reason=self.forecast.get('message') or 'Prices/weather unavailable; using temperature control.'
            if chosen is None and self.forecast.get('steps'):
                fallback_reason='The current plan cannot be applied: it is stale, outside its command interval, or required live readings are unavailable.'
            self.control = {**bounds,**(chosen or {'mode':'Thermostat fallback', 'reason':fallback_reason})}
            if chosen is not None:
                chosen.update({**bounds,'c1_transition':{'direction':self.data['c1_direction'],'time':self.data['c1_changed']}})
            response = self.offset_learner.parameters()
            recovery_offset = self.degree_recovery.offset(states, now, bounds['room_max_c'], number(response.get('offset_gain')))
            target_settling = primary_target_settling(states, now, self.data['c1_changed'])
            cap = states.get(CAP_ENTITY)
            compressor_only = (not self.inline_heat_allowed
                               or (fresh(cap, now) and cap.state == power_option(cap, 0)))
            result = calculate(states, now, dt_util.now().hour,
                self.short_since is not None and now-self.short_since >= 900, control=chosen,options=options,
                response=response, compressor_heat_kw=self.native_heat_kw,
                recovery_offset=recovery_offset, temporary_heat=self.learner.temporary_heat.profile(now),
                target_settling=target_settling, compressor_only=compressor_only, resuming=resuming)
            if result is None:
                result = {'targets':[], 'writes':restore_dhw(states)}
                self.status = 'Waiting for readings'
            else:
                self.status = 'Waiting for readings' if not result['targets'] else 'Write failed' if self.write_failed else 'Running'
            self.targets = result['targets']
            balance = result.get('capacity_balance')
            if self.degree_recovery.active:
                target_dm = self.degree_recovery.event['target_dm']
                self.control['reason'] = f'Rebuilding heating demand to {target_dm:g} degree minutes after a sudden reset.'
                self.control['degree_minute_recovery'] = self.degree_recovery.event
                if recovery_offset is not None:
                    self.control['offset_c1'] = recovery_offset
            elif result.get('primary_capacity_protected'):
                self.control['offset_c1'] = result['offset_c1']
                self.control['reason'] = ('Waiting for the primary supply target to settle' if target_settling
                                          else 'Preserving compressor demand from live primary readings')
            elif result.get('temporary_heat_trim') and not self.control.get('locked'):
                self.control['offset_c1'] = result['offset_c1']
                self.control['reason'] = 'Keeping heat available to the cooler room.'
            elif balance and not self.control.get('locked'):
                self.control['capacity_balance'] = balance
                self.control['offset_c1'] = balance['offset']
                self.control['reason'] = 'Matching the primary target to available heat while downstairs recovers'
            elif chosen and chosen.get('confirm_capacity_balance'):
                self.control['offset_c1'] = result.get('offset_c1')
                self.control['reason'] = 'Rechecking the primary supply and compressor before balancing'
            elif (chosen and result.get('offset_c1') is not None
                  and result['offset_c1'] != chosen.get('offset_c1')):
                self.control['offset_override'] = 'Primary direction commitment or actuator limit'
            self.control['resolved_offsets'] = [result.get('offset_c1'), result.get('offset_c2')]
            self.control['fallback_release']=result.get('fallback_release',False)
            self.control['c1_commitment_until']=self.data['c1_changed']+2880. if self.data['c1_direction'] else None
        self.control['space_heating_enabled'] = heating
        self.control['command_not_before'] = self._command_not_before(now)
        self.control['inline_heat'] = self._inline_status()
        fan_choice = None
        if device:
            actual = observed_mode(states, now)
            forecast_ready = bool(self.forecast.get('steps') and result['targets'] and self.data['enabled']
                                  and self.control.get('mode') != 'Thermostat fallback')
            fan_choice = hourly_choice(actual, now, lease, self.forecast, ventilation_enabled and forecast_ready)
            fan_request = requested_mode(actual, now, lease, fan_choice)
            if (fan_request == MINIMUM_MODE and fan_choice and fan_choice.get('coast_override')
                    and len(result['writes']) >= 3 and C2 not in self.data['heating_resume']):
                # The mandatory hourly fan change takes the secondary shunt's
                # place in this batch. C1 and hot-water writes are preserved.
                result['writes'] = [write for write in result['writes'] if write[0] != C2]
            if fan_request is not None and len(result['writes']) < 3:
                result['writes'].append((VENTILATION_ACTION, fan_request))
            elif fan_request is None and fan_choice:
                self.data['ventilation_lease'] = {'mode': actual, 'until': fan_choice['end'], 'device': device,
                                                 'native_expires_at': native_expiry(lease, now) if actual else None}
                await self.store.async_save(dict(self.data))
            elif actual == 0 and lease and now >= fan_until:
                self.data['ventilation_lease'] = {}
                await self.store.async_save(dict(self.data))
            current_lease = self.data['ventilation_lease']
            active_lease = actual == current_lease.get('mode')
            self.control['ventilation'] = {**self.forecast.get('ventilation', {}), 'active_mode': actual,
                'committed_until': (lease_end(current_lease, now) or None) if active_lease else None,
                'native_expires_at': (native_expiry(current_lease, now) or None) if active_lease else None}
            if not ventilation_enabled:
                self.control['ventilation']['reason'] = 'Ventilation optimisation is off'
            elif actual is None:
                self.control['ventilation']['reason'] = 'Waiting for a matching preset fan speed'
            elif actual and not owned_preset(actual, current_lease, now):
                self.control['ventilation']['reason'] = 'Waiting for the heat pump to return to Normal'
            else:
                self.control['ventilation'].setdefault('reason', 'Waiting for a usable ventilation forecast')
        elif ventilation_enabled:
            self.control['ventilation'] = {'reason': 'myUplink fan preset control is unavailable'}
        self.control['pending_writes']=[{'entity':e,'requested':v} for e,v in result['writes']]
        hold_until=number(self.control.get('hold_until')) or 0.
        if self.data['enabled'] and self.control.get('locked') and hold_until>now:
            # A C2-only write during the final minute of a modelled hold would
            # reserve another full budget window ahead of the next joint action.
            self.control['command_not_before']=max(self.control['command_not_before'],hold_until)
            self.control['pending_writes']=[]
            self._blocked = 'Locked command interval'
            return
        # Unchanged settings do not consume a cloud-write interval. Existing
        # persisted gates remain honoured after an upgrade/reload.
        if not result['writes']:
            if self.write_failed:
                self.write_failed=False
                if self.status=='Write failed':
                    self.status='Running'
            # Keep hold decisions observable without reserving a native write.
            if not self.decision_log or now-self.decision_log[-1]['time']>=900 or self.decision_log[-1]['control'].get('mode')!=self.control.get('mode'):
                self._record_decision(now,[],states)
                if self.predictor and not self.forecast.get('plan_id'):
                    await self._save_predictions()
            return
        inline_window = self._next_inline_window(now)
        if self.data['enabled'] and inline_window and inline_window['start'] < now + WRITE_INTERVAL + 60:
            # Keep the batch available if a reply arrives just before the window.
            self._blocked = 'Upcoming inline heater window'
            return
        if not self._write_window_open(now):
            self._blocked = 'Cloud write interval'
            return
        await self._write_settings(now, states, result['writes'], device=device, fan_choice=fan_choice,
                                   recovery_offset=recovery_offset)

    async def _write_settings(self, now, states, writes, *, device=None, fan_choice=None, recovery_offset=None):
        """Dispatch a serialized batch and reserve it durably before calling myUplink."""
        self.data['last_cycle'] = now
        await self.store.async_save(dict(self.data))
        failed = False
        attempts = []
        for entity, value in writes:
            if self.stopping:
                break
            release = (entity == 'select.vp_comfort_mode' and value == 'Normal'
                       or entity == VENTILATION_ACTION and value == 0)
            if not self.data['enabled'] and not release:
                continue
            self.data['last_attempt'] = self.clock()
            if entity in self.data['heating_resume']:
                self.data['heating_resume'] = {**self.data['heating_resume'], entity: self.data['last_attempt']}
            # A failed durable reservation must prevent the cloud call.
            await self.store.async_save(dict(self.data))
            if self.stopping:
                break
            if not self.data['enabled'] and not release:
                continue
            domain = entity.split('.')[0]
            try:
                attempts.append({'entity':entity,'requested':value,'success':False,'at':self.data['last_attempt']})
                if entity == VENTILATION_ACTION:
                    await self.hass.services.async_call('myuplink', 'set_datapoint',
                        {'device_id': device, 'datapoint_id': MODE_DATAPOINT, 'value': str(value)}, blocking=True)
                    self.data['ventilation_lease'] = {'mode': value, 'device': device,
                        'until': fan_choice['end'] if fan_choice else 0.,
                        'native_expires_at': self.clock() + NATIVE_PERIOD if value else None}
                    if self.predictor:
                        self.predictor.last_refresh = None
                else:
                    await self.hass.services.async_call(domain,
                        'set_value' if domain == 'number' else 'select_option',
                        {'entity_id': entity, 'value' if domain == 'number' else 'option': value}, blocking=True)
                attempts[-1]['success'] = True
                if entity == C1 and self.data['space_heating_enabled']:
                    before=number(states[entity].state)
                    if before is not None and abs(value-before)>.01:
                        if recovery_offset is None:
                            self.data['c1_direction'] = 1. if value > before else -1.
                            self.data['c1_changed'] = self.clock()
                        else:
                            self.data['c1_direction'] = self.data['c1_changed'] = 0.
            except Exception:
                self.status = 'Write failed'
                failed = True
                _LOGGER.exception('NIBE setting request failed for %s; attempt consumed', entity)
            finally:
                self.data['last_attempt'] = self.clock()
                await self.store.async_save(dict(self.data))

        self.write_failed = failed
        self.control['command_not_before'] = self._command_not_before(self.clock())
        self._record_decision(now,attempts,states)
        self._attempts.extend(attempts)
        if self.predictor and not self.forecast.get('plan_id'):
            await self._save_predictions()

    def _batch_not_before(self):
        return max(float(self.data['last_cycle']), float(self.data['last_attempt'])) + WRITE_INTERVAL

    def _write_window_open(self, now):
        return now >= self._batch_not_before()

    def _command_not_before(self, now):
        """Earliest ordinary batch, accounting for an outstanding cap write."""
        earliest = max(now, self._batch_not_before())
        if self.data['inline_restore'] and self.data['inline_zero_requested'] is None:
            close = max(now, self.data['inline_close_not_before'] or 0., (self.inline_active_until or 0.) - 60)
            earliest = max(earliest, close + WRITE_INTERVAL)
        return earliest

    def _latest_inline_plan(self, now):
        if self.data['space_heating_enabled'] and 0 <= now - self.forecast.get('generated_at', 0) <= 1200:
            return self.forecast.get('inline_plan')
        return None

    def _next_inline_window(self, now):
        plan = self._latest_inline_plan(now)
        if not self.inline_heat_allowed or not plan:
            return None
        return next((window for window in plan['windows']
                     if self.data['inline_used_until'] <= window['start']
                     and now < window['start'] + START_GRACE), None)

    def _inline_status(self):
        now = self.clock()
        if self.data['inline_restore']:
            active = self.inline_heat_allowed and self.inline_active_until is not None and now < self.inline_active_until
            requested = self.data['inline_zero_requested']
            if active:
                state = 'Permitted during planned window'
            elif not self.inline_cap_available:
                state = '0 kW unconfirmed · cap unavailable'
            elif requested is not None:
                state = 'Awaiting 0 kW confirmation'
            else:
                state = 'Returning to 0 kW'
            return {'state': state, 'end': self.inline_active_until, 'restore_pending': not active,
                    'cap_available': self.inline_cap_available,
                    'close_not_before': self.data['inline_close_not_before'],
                    'zero_requested_at': requested}
        if not self.data['inline_heat_allowed']:
            return {'state': 'Blocked'}
        if not self.inline_heat_allowed:
            return {'state': 'Paused'}
        next_window = self._next_inline_window(now)
        return {'state': 'Scheduled' if next_window else 'Allowed',
                'start': next_window['start'] if next_window else None}

    async def _set_inline_cap(self, option, window=None):
        """Use a dedicated batch and reserve it before touching the cloud."""
        now = self.clock()
        # While restoration is pending the only competing writes are manual
        # curve switches. Those may never move the reserved automatic slot.
        reserved = self.data['inline_close_not_before'] if self.data['inline_restore'] and not window else None
        if self.stopping or now < (reserved or self._batch_not_before()):
            return False
        if window and (not self.inline_heat_allowed or now >= window['start'] + START_GRACE):
            return False
        # Persist consumption and restoration together. If persistence fails,
        # no call was made and the close slot is still due on the next tick.
        reservation = {'last_cycle': now, 'last_attempt': now, 'inline_restore': True,
                       'inline_close_not_before': now + WRITE_INTERVAL, 'inline_zero_requested': None}
        if window:
            reservation['inline_used_until'] = window['end']
        await self.store.async_save({**self.data, **reservation})
        self.data.update(reservation)
        try:
            if self.stopping or (window and (not self.inline_heat_allowed
                    or self.clock() >= window['start'] + START_GRACE)):
                return False
            # A timeout may still have reached the pump. Only a later
            # reported zero can resolve it. A crash before saving this time
            # leaves the durable obligation to send zero again.
            if window is None:
                self.data['inline_zero_requested'] = self.clock()
            attempt = {'entity': CAP_ENTITY, 'requested': option, 'success': False, 'at': self.clock()}
            self._attempts.append(attempt)
            await self.hass.services.async_call(
                'select', 'select_option', {'entity_id': CAP_ENTITY, 'option': option}, blocking=True)
            attempt['success'] = True
            self.inline_active_until = window['end'] if window else None
            return True
        except Exception:
            self.inline_active_until = None
            _LOGGER.exception('NIBE inline power cap write failed')
            return False
        finally:
            self.data['last_attempt'] = self.clock()
            self.data['inline_close_not_before'] = self._batch_not_before()
            await self.store.async_save(dict(self.data))

    def _close_option(self, cap):
        # Unavailable/restored entities can retain their old list of options.
        # Do not spend the reserved batch on an unavailable service target.
        off = power_option(cap, 0)
        self.inline_cap_available = bool(off and cap.state not in ('unknown', 'unavailable')
                                         and not cap.attributes.get('restored'))
        return off if self.inline_cap_available else None

    def _report_inline_hold(self):
        detail = self._inline_status()
        if detail.get('restore_pending'):
            self.status = 'Restoring 0 kW' if self.data['enabled'] else 'Paused'
            self.control = {'mode': self.status, 'reason': detail['state'],
                            'space_heating_enabled': self.data['space_heating_enabled']}
        self.control.update(inline_heat=detail, command_not_before=self._command_not_before(self.clock()),
                            pending_writes=[])

    async def _inline_tick(self, states, now, *, allow_start=True):
        """Return True while heater operation reserves the cloud write batch."""
        cap = states.get(CAP_ENTITY)
        off = self._close_option(cap)
        if self.data['inline_restore'] and await self._confirmed_inline_off(cap, off, now):
            return False
        # An external positive cap also needs a durable reservation, even
        # when this tick is too early to issue the close command.
        if not self.data['inline_restore'] and off and fresh(cap, now) and cap.state != off:
            self.data.update(inline_restore=True, inline_close_not_before=self._batch_not_before(),
                             inline_zero_requested=None)
            await self.store.async_save(dict(self.data))
        if self.data['inline_restore']:
            if self.inline_active_until is None or not self.inline_heat_allowed or now >= self.inline_active_until - 60:
                self.inline_active_until = None
                if off:
                    await self._set_inline_cap(off)
            self._report_inline_hold()
            return True
        window = self._next_inline_window(now)
        if not allow_start or not window or now < window['start']:
            return False
        priority = states.get(PRIORITY)
        dm = states.get('sensor.vp_degree_minutes_2')
        deficit = number(dm.state) if fresh(dm, now) else None
        temperatures = [number(states[e].state) if fresh(states.get(e), now) else None for e in (ROOM1, ROOM2)]
        upper = self.forecast.get('model', {}).get('room_max_c', 20.5)
        if (self._write_window_open(now) and supports_window(states, now, window['kw'])
                and cap.state == off and fresh(priority, now) and priority.state == 'Heating'
                and all(v is not None and 5 <= v < upper for v in temperatures)
                and deficit is not None and deficit <= self.offset_learner.aux_dm):
            await self._set_inline_cap(power_option(cap, window['kw']), window)
        self._report_inline_hold()
        return True

    async def _confirmed_inline_off(self, cap, off, now):
        requested = number(self.data['inline_zero_requested'])
        if requested is None or not off or not _reported_after(cap, requested, now) or cap.state != off:
            return False
        cleared = {'inline_restore': False, 'inline_zero_requested': None, 'inline_close_not_before': None}
        await self.store.async_save({**self.data, **cleared})
        self.data.update(cleared)
        self.inline_active_until = None
        if self.predictor:
            self.predictor.last_refresh = None
        return True

    async def async_prepare_unload(self):
        async with self.lock:
            if not self.data['inline_restore']:
                return True
            self.inline_active_until = None
            cap = self.hass.states.get(CAP_ENTITY)
            off = self._close_option(cap)
            if await self._confirmed_inline_off(cap, off, self.clock()):
                return True
            if off:
                await self._set_inline_cap(off)
            return False

    def _morning_completed(self, now):
        today=datetime.fromtimestamp(now,self.accounting.zone).date().isoformat()
        return self.data.get('dhw_morning_completed_date')==today

    async def _observe_morning_completion(self, states, now):
        # Record a measured completion, never a forecasted one. A new local date
        # naturally starts a new goal; ordinary post-06:00 draw-off must not
        # retroactively mark this morning's already-completed goal as missed.
        if not self.data['enabled']:
            return
        local=datetime.fromtimestamp(now,self.accounting.zone)
        today=local.date().isoformat()
        if local.hour<6 or self.data.get('dhw_morning_completed_date')==today:
            return
        readings=[states.get(e) for e in ('sensor.vp_hot_water_top_bt7','sensor.vp_hot_water_charging_bt6')]
        values=[number(s.state) if fresh(s,now) else None for s in readings]
        if any(v is None or not 10<=v<=80 for v in values):
            return
        ceiling=number(self.forecast.get('model',{}).get('tank_max_c'))
        if ceiling is None:
            ceiling=number(self.learner.parameters().get('tank_max_c'))
        if ceiling is not None and sum(values)/2>=ceiling-.5:
            self.data['dhw_morning_completed_date']=today
            await self.store.async_save(dict(self.data))
            if self.predictor:
                # Completion changes the morning constraint, so don't retain
                # an old forced-recovery plan until the usual price refresh.
                self.predictor.last_refresh=None

    def _record_decision(self, now, attempts, states):
        heat_balance = self.forecast.get('planning', {}).get('heat_balance')
        self.decision_log=(self.decision_log+[{'time':now,'plan_id':self.forecast.get('plan_id'),'control':dict(self.control),
            'targets':self.targets[:],'attempts':attempts,
            **({'heat_balance': heat_balance} if heat_balance else {}),
            'rooms':[states[e].state if e in states else None for e in
                ('sensor.ovanvaning_temperature','sensor.nedervaning_temperature')]}])[-512:]
