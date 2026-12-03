"""Record completed forecasts and optionally phrase each update with Liquid AI."""

import asyncio
from datetime import datetime
import json
import logging
from math import isfinite
import os
from pathlib import Path
from random import randrange
import re
import sys
from time import monotonic

from homeassistant.helpers.storage import Store

from .plan_narrator import MODEL_NAME

_LOGGER = logging.getLogger(__name__)
_INSTALL_RETRY_SECONDS = 3600
_NARRATION_RETRY_SECONDS = 900
_VERSION = '0.3.38'
_WHEELS = {
    'musllinux_1_2_aarch64': ('musllinux_1_2_aarch64', '72ede898e86e5bf87ef58f77eb783f4bcdc935f7c487dd439242db8c15081726'),
    'musllinux_1_2_x86_64': ('musllinux_1_2_x86_64', '8d0d83923a702dbaa76b00c41c5650308e277e2a406daa0db1ee246b2a1646e1'),
    'manylinux_2_17_aarch64': ('manylinux2014_aarch64.manylinux_2_17_aarch64', 'ba02704e16b02e2f6f85b0c9b01f6efcb86b8427385f825788493d949a80778a'),
    'manylinux_2_17_x86_64': ('manylinux2014_x86_64.manylinux_2_17_x86_64', '9a27213ff2b65614f3a25d87cf1721829588ed475650e84ded16a8dedb033426'),
}
_ACTIONS = {
    'heat': ('keep the heat coming', 'send some warmth your way', 'warm things up'),
    'off': ('take a breather', 'give the heating a little rest', 'ease off'),
    'dhw': ('get some hot water ready for you', 'give the hot water a top-up', 'warm up the water'),
}
_OPENERS = (
    ('Hey there! I’ll {action} {window}.', 'Hi! My plan is to {action} {window}.'),
    ('I’m going to {action} {window}.', 'For now, I think I’ll {action} {window}.'),
    ('A little update from me. I’ll {action} {window}.', 'Quick heads-up. I’ll {action} {window}.'),
    ('Here’s what I’m thinking. I’ll {action} {window}.', 'I’ve got a plan. I’ll {action} {window}.'),
    ('I think I can {action} {window}.', 'I’m aiming to {action} {window}.'),
    ('Hello again! I’ll {action} {window}.', 'Let’s keep things comfy. I’ll {action} {window}.'),
)
_TRANSITIONS = (
    ('Then I’ll {action} from {start} until {end}.', 'After that, I’ll {action} from {start} to {end}.'),
    ('At {start}, I’ll {action} until {end}.', 'Come {start}, I’ll {action} until {end}.'),
    ('From {start} to {end}, I’m planning to {action}.', 'Next up, I’ll {action} from {start} to {end}.'),
)
_REASONS = {
    'Recovering comfort and reserves': (
        'I’m giving the house and hot water a chance to catch up.',
        'I’m doing my best to get the warmth and hot water back on track.',
    ),
    'Preparing hot water in a planned charging window': (
        'I’ve set aside some time to get the hot water ready for you.',
        'I’m leaving myself a little time to warm your water.',
    ),
    'Balancing electricity price, stored heat and indoor comfort': (
        'I’m trying to keep you comfy and make the most of the warmth the house already has.',
        'I’m keeping an eye on the price while I hold on to the warmth we’ve got.',
        'I’m trying to time the heating around the price so I can keep you comfy.',
    ),
    'Forecast heating capacity falls short of the room minimum': (
        'I’ll do what I can, though it may be tough to keep the house as warm as planned.',
        'I’ll do my best to keep you warm, though the rooms may get cooler than planned.',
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


def varied_phrasing(voice, *choices):
    # Alternate between disjoint groups even when Liquid favors the first option.
    return choices[voice % 2::2]


def plan_sentences(forecast, runs, zone, active, inline_allowed, voice):
    timestamp = forecast['generated_at']
    if not runs:
        return [('I’m waiting on a bit more information before I can plan ahead.',)]

    def clock(point):
        return local_time(point, timestamp, zone)

    start, end, action, first_price = runs[0]
    first = _ACTIONS[action][voice % len(_ACTIONS[action])]
    starts_now = start <= timestamp + 60
    window = f'until {clock(end)}' if starts_now else f'from {clock(start)} to {clock(end)}'
    sentences = [tuple(opener.format(action=first, window=window) for opener in _OPENERS[voice])]
    cold_night = any(finite_number(row.get('outdoor')) and row['outdoor'] <= 0
                     and finite_number(row.get('start')) and timestamp <= row['start'] < timestamp + 12 * 3600
                     and datetime.fromtimestamp(row['start'], zone).hour in (22, 23, 0, 1, 2, 3, 4, 5)
                     for row in forecast.get('steps', ()))
    if cold_night:
        night = 'tonight' if datetime.fromtimestamp(timestamp, zone).hour >= 6 else 'over the next few hours'
        sentences.append(varied_phrasing(voice, f'Looks like it’ll get chilly {night}.',
            f'We’ve got some chilly weather on the way {night}.', f'I’ve got the colder weather {night} in mind.',
            f'It looks like I’ll have some chilly weather to deal with {night}.'))
    if len(runs) > 1:
        start, end, action, price = runs[1]
        then = _ACTIONS[action][(voice + 1) % len(_ACTIONS[action])]
        transitions = _TRANSITIONS[voice % len(_TRANSITIONS)]
        sentences.append(tuple(line.format(action=then, start=clock(start), end=clock(end)) for line in transitions))
        if starts_now and finite_number(first_price) and finite_number(price) and abs(price - first_price) >= .05:
            if price < first_price:
                sentences.append(varied_phrasing(voice, 'Power looks cheaper by then.',
                    'By then, we should get a break on electricity prices.', 'I’m expecting electricity to cost less by then.',
                    'By then, power should be costing us less.'))
            else:
                sentences.append(varied_phrasing(voice, 'Power looks pricier by then.',
                    'Looks like the price of power will have gone up by then.', 'I’m expecting electricity to cost more by then.',
                    'Electricity’s set to get a bit dearer by then.'))
    if all(run[2] != 'dhw' for run in runs[:2]):
        hot_water = next((run for run in runs[2:] if run[2] == 'dhw'), None)
        if hot_water:
            window = f'from {clock(hot_water[0])} to {clock(hot_water[1])}'
            sentences.append(varied_phrasing(voice, f'I’ve also set aside time {window} to get some hot water ready for you.',
                f'I’ll give the hot water a top-up {window}, too.', f'I’ll make time for your hot water {window}.',
                f'You’ll also find me warming the water {window}.'))
    if reasons := _REASONS.get(forecast.get('message')):
        sentences.append((reasons[voice % len(reasons)],))
    windows = (forecast.get('inline_plan') or {}).get('windows') or ()
    if windows and finite_number(windows[0].get('start')):
        start = clock(windows[0]['start'])
        if inline_allowed:
            sentences.append(varied_phrasing(voice, f'I might call on the backup heater from {start}.',
                f'I may need a little help from the backup heater at {start}.',
                f'I’m keeping the backup heater in mind for {start}.', f'I might bring in some extra heat at {start}.'))
        else:
            sentences.append(varied_phrasing(voice,
                f'I could use a hand from the backup heater at {start}. It’s switched off in Smart Control.',
                f'The backup heater could help at {start}. I’ll leave it off for you.',
                f'I can see where backup heat would help at {start}. It’s turned off for now.',
                f'I’ll leave the backup heater off, even though it could help at {start}.'))
    if not active:
        sentences.insert(0, ('Here’s a preview of what I’d do.',))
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
        self._voice = randrange(len(_OPENERS))
        self._last_stamp = None
        self._last_failure = None
        self._pending = None
        self._task = None
        self._loaded = False
        self._closed = False
        self._model = None
        self._retry_after = 0.

    def start(self):
        if not self._closed and (self._task is None or self._task.done()):
            self._task = self.hass.async_create_background_task(self._work(), 'NIBE plan journal')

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
            voice = self._voice
            self._voice = (voice + 1) % len(_OPENERS)
            sentences = plan_sentences(forecast, runs, self.zone, active, inline_allowed, voice)
            entry = {'time': timestamp, 'text': ' '.join(choices[0] for choices in sentences),
                     'narrated': False, 'voice': voice}
            self.entries = [entry]
            self._pending = (entry, sentences if runs and active else None)
            self.start()
        except Exception:
            _LOGGER.exception('Unable to record the NIBE plan journal entry')

    async def _work(self):
        if not self._loaded:
            self._loaded = True
            try:
                history = (await self.store.async_load() or {}).get('entries', [])
                if not self.entries and isinstance(history, list):
                    # v0.46.0 saved newest first. Keep only the current message.
                    current = next((entry for entry in history if isinstance(entry, dict)
                                    and finite_number(entry.get('time')) and isinstance(entry.get('text'), str)
                                    and len(entry['text']) <= 2000), None)
                    if current:
                        self.entries = [current]
                        voice = current.get('voice')
                        if type(voice) is int:
                            self._voice = (voice + 1) % len(_OPENERS)
                        self.notify()
                    if history != self.entries:
                        await self._save()
            except Exception:
                _LOGGER.warning('Could not restore the current NIBE plan message', exc_info=True)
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
                            if self.entries and self.entries[0] is entry:
                                self.entries = [{**entry, 'text': reply, 'narrated': True}]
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
