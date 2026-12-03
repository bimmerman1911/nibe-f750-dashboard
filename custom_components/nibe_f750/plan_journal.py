"""Record completed forecasts and optionally phrase each update with Liquid AI."""

import asyncio
from datetime import datetime
import json
import logging
from math import isfinite
import os
from pathlib import Path
import re
import sys
from time import monotonic

from homeassistant.helpers.storage import Store

from .plan_narrator import MODEL_NAME

_LOGGER = logging.getLogger(__name__)
_HISTORY = 16
_INSTALL_RETRY_SECONDS = 3600
_NARRATION_RETRY_SECONDS = 900
_VERSION = '0.3.38'
_WHEELS = {
    'musllinux_1_2_aarch64': ('musllinux_1_2_aarch64', '72ede898e86e5bf87ef58f77eb783f4bcdc935f7c487dd439242db8c15081726'),
    'musllinux_1_2_x86_64': ('musllinux_1_2_x86_64', '8d0d83923a702dbaa76b00c41c5650308e277e2a406daa0db1ee246b2a1646e1'),
    'manylinux_2_17_aarch64': ('manylinux2014_aarch64.manylinux_2_17_aarch64', 'ba02704e16b02e2f6f85b0c9b01f6efcb86b8427385f825788493d949a80778a'),
    'manylinux_2_17_x86_64': ('manylinux2014_x86_64.manylinux_2_17_x86_64', '9a27213ff2b65614f3a25d87cf1721829588ed475650e84ded16a8dedb033426'),
}
_ACTIONS = {'heat': 'heat the house', 'off': 'let the compressor rest', 'dhw': 'heat the hot-water tank'}
_REASONS = {
    'Recovering comfort and reserves': (
        'I’m aiming to restore room comfort or the hot-water reserve.',
        'My priority in this plan is to recover room comfort or the hot-water reserve.',
    ),
    'Preparing hot water in a planned charging window': (
        'I’ve reserved time to recharge the hot-water tank.',
        'I’m making room in the plan to recharge the hot-water tank.',
    ),
    'Balancing electricity price, stored heat and indoor comfort': (
        'I’m balancing electricity prices with the warmth already stored in the house and the comfort limits.',
        'I’ve taken electricity prices, stored warmth and indoor comfort into account.',
    ),
    'Forecast heating capacity falls short of the room minimum': (
        'I expect the available heating capacity to fall short of the room temperature minimum.',
        'With the heat available, I expect a room temperature below the minimum.',
    ),
}


def finite_number(value):
    return type(value) in (float, int) and isfinite(value)


def runtime_requirement():
    from packaging.tags import sys_tags

    for tag in sys_tags():
        if tag.platform in _WHEELS:
            suffix, checksum = _WHEELS[tag.platform]
            return ('llama-cpp-python @ https://github.com/abetlen/llama-cpp-python/releases/download/'
                    f'v{_VERSION}/llama_cpp_python-{_VERSION}-py3-none-{suffix}.whl#sha256={checksum}')
    return None


def activity_runs(forecast):
    """Use native activity times, including changes inside a price slot."""
    runs = []
    timestamp = forecast.get('generated_at')
    for row in forecast.get('steps', ()):
        for event in row.get('activity') or (row,):
            start, end, action = (event.get(k) for k in ('start', 'end', 'action'))
            if not (finite_number(start) and finite_number(end) and action in _ACTIONS):
                continue
            if finite_number(timestamp):
                start = max(start, timestamp)
            if end <= start:
                continue
            if runs and runs[-1][2] == action and abs(runs[-1][1] - start) < 1:
                previous = runs[-1]
                runs[-1] = (previous[0], end, action, previous[3])
            else:
                runs.append((start, end, action, row.get('price')))
    return runs


def local_time(timestamp, reference, zone):
    local = datetime.fromtimestamp(timestamp, zone)
    day = datetime.fromtimestamp(reference, zone).date()
    text = local.strftime('%H:%M' if local.date() == day else '%a %H:%M')
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        text += local.strftime(' %Z')
    return text


def plan_sentences(forecast, runs, previous, zone, active, inline_allowed):
    timestamp = forecast['generated_at']
    message = str(forecast.get('message') or '')[:220].strip().rstrip('.')
    if not runs:
        text = f'I don’t have a forecast schedule. {message}.' if message else 'I don’t have a forecast schedule yet.'
        return [(text,)]

    def clock(point):
        return local_time(point, timestamp, zone)

    start, end, action, _ = runs[0]
    first = _ACTIONS[action]
    if start <= timestamp + 60:
        sentences = [(f'I plan to {first} until {clock(end)}.', f'My plan is to {first} until {clock(end)}.')]
    else:
        sentences = [(f'I plan to {first} from {clock(start)} to {clock(end)}.',
                      f'From {clock(start)} to {clock(end)}, I plan to {first}.')]
    old_action = next((old for a, b, old, _ in previous if a <= start < b), None)
    if old_action is not None and old_action != action:
        sentences.append((f'My previous plan was to {_ACTIONS[old_action]} at {clock(start)}.',))
    if len(runs) > 1:
        start, end, action, price = runs[1]
        then = _ACTIONS[action]
        if finite_number(price) and forecast.get('currency') == 'SEK':
            price_text = f'{price:.2f} SEK/kWh'
            sentences.append((f'At {clock(start)}, when the forecast price is {price_text}, I plan to {then} until {clock(end)}.',
                              f'I’ll then {then} from {clock(start)} to {clock(end)}, with a starting price of {price_text}.'))
        else:
            sentences.append((f'I’ll then {then} from {clock(start)} to {clock(end)}.',
                              f'From {clock(start)} to {clock(end)}, I plan to {then}.'))
    if all(run[2] != 'dhw' for run in runs[:2]):
        hot_water = next((run for run in runs[2:] if run[2] == 'dhw'), None)
        if hot_water:
            sentences.append((f'I’ve also planned hot water from {clock(hot_water[0])} to {clock(hot_water[1])}.',))
    if message:
        sentences.append(_REASONS.get(message, (f'The planner reports “{message}”.',)))
    balance = forecast.get('planning', {}).get('heat_balance', {})
    coast, selected = balance.get('coast') or {}, balance.get('selected') or {}
    coast_min, selected_min = coast.get('coldest_room_c'), selected.get('coldest_room_c')
    if finite_number(coast_min) and finite_number(selected_min) and abs(coast_min - selected_min) >= .2:
        sentences.append((f'The coasting option I evaluated reached {coast_min:.1f} °C at its coldest, '
                          f'compared with {selected_min:.1f} °C in this plan.',))
    windows = (forecast.get('inline_plan') or {}).get('windows') or ()
    if windows and finite_number(windows[0].get('start')):
        start = clock(windows[0]['start'])
        if inline_allowed:
            sentences.append((f'I found an inline-heater candidate starting at {start}.',))
        else:
            sentences.append((f'I found an inline-heater candidate starting at {start}, but inline heat was blocked.',))
    if not active:
        sentences.append(('This was a forecast preview while adaptive control was inactive.',))
    return sentences


def valid_narration(reply, sentences):
    if not isinstance(reply, str) or len(reply) > 2000:
        return False
    pattern = ' '.join('(?:' + '|'.join(re.escape(s) for s in choices) + ')' for choices in sentences)
    return re.fullmatch(pattern, reply) is not None


class PlanJournal:
    def __init__(self, hass, zone, notify):
        self.hass = hass
        self.zone = zone
        self.notify = notify
        self.store = Store(hass, 1, 'nibe_f750.plan_journal')
        self.entries = []
        self._previous = []
        self._last_stamp = None
        self._last_failure = None
        self._pending = None
        self._task = None
        self._loaded = False
        self._closed = False
        self._model = None
        self._retry_after = 0.

    def capture(self, forecast, active, inline_allowed):
        """Publish the factual entry without waiting for storage or inference."""
        if self._closed:
            return
        try:
            timestamp = forecast.get('generated_at')
            if not finite_number(timestamp) or self._last_stamp == timestamp:
                return
            self._last_stamp = timestamp
            runs = activity_runs(forecast)
            failure = forecast.get('message') if not runs else None
            if failure and failure == self._last_failure:
                return
            self._last_failure = failure
            sentences = plan_sentences(forecast, runs, self._previous, self.zone, active, inline_allowed)
            self._previous = runs
            entry = {'time': timestamp, 'text': ' '.join(choices[0] for choices in sentences), 'narrated': False}
            self.entries = [entry, *self.entries][:_HISTORY]
            self._pending = (entry, sentences if runs and active else None)
            if self._task is None or self._task.done():
                self._task = self.hass.async_create_background_task(self._work(), 'NIBE plan journal')
        except Exception:
            _LOGGER.exception('Unable to record the NIBE plan journal entry')

    async def _work(self):
        if not self._loaded:
            self._loaded = True
            try:
                history = (await self.store.async_load() or {}).get('entries', [])
                current = {entry['time']: entry for entry in self.entries}
                for entry in history[:_HISTORY]:
                    if (isinstance(entry, dict) and finite_number(entry.get('time'))
                            and isinstance(entry.get('text'), str) and len(entry['text']) <= 2000):
                        current.setdefault(entry['time'], entry)
                restored = sorted(current.values(), key=lambda entry: entry['time'], reverse=True)[:_HISTORY]
                if self.entries != restored:
                    self.entries = restored
                    self.notify()
            except Exception:
                _LOGGER.warning('Could not read the previous NIBE plan journal', exc_info=True)
        while self._pending is not None:
            entry, sentences = self._pending
            self._pending = None
            await self._save()
            if sentences and monotonic() >= self._retry_after and self._pending is None:
                try:
                    if self._model is None:
                        self._model = await self._prepare()
                    if self._model is not None and self._pending is None:
                        request = {'context': entry['text'], 'sentences': sentences}
                        reply = json.loads(await self._run('narrate', self._model, 60, request))
                        if valid_narration(reply, sentences):
                            narrated = {**entry, 'text': reply, 'narrated': True}
                            self.entries = [narrated if saved is entry else saved for saved in self.entries]
                            await self._save()
                        else:
                            _LOGGER.debug('Liquid narration did not match the planner facts; using the built-in summary')
                except Exception as error:
                    self._retry_after = monotonic() + (_INSTALL_RETRY_SECONDS if self._model is None else _NARRATION_RETRY_SECONDS)
                    _LOGGER.warning('Local NIBE narration unavailable; using built-in summaries (%s)', error)
            if not self._closed:
                self.notify()

    async def _save(self):
        try:
            await self.store.async_save({'entries': self.entries})
        except Exception:
            _LOGGER.warning('Could not save the NIBE plan journal', exc_info=True)

    async def _prepare(self):
        requirement = runtime_requirement()
        if requirement is None:
            self._retry_after = float('inf')
            return None
        from homeassistant.requirements import async_process_requirements

        await async_process_requirements(self.hass, 'nibe_f750_narration', [requirement])
        model = Path(self.hass.config.path('.storage', 'nibe_f750.narration', MODEL_NAME))
        await self._run('prepare', model, 300)
        return model

    async def _run(self, action, model, timeout, request=None):
        worker = Path(__file__).with_name('plan_narrator.py')
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(path for path in sys.path if path),
               'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1'}
        process = await asyncio.create_subprocess_exec(sys.executable, str(worker), action, str(model),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        try:
            data = json.dumps(request).encode() if request is not None else None
            result, errors = await asyncio.wait_for(process.communicate(data), timeout)
            if process.returncode:
                reason = errors.decode(errors='replace').strip().splitlines()[-1:] or ['worker stopped']
                raise RuntimeError(f'{action} exited with code {process.returncode}: {reason[0][:240]}')
            return result
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()

    async def async_stop(self):
        self._closed = True
        self._pending = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
