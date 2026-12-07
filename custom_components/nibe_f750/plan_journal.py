"""Record completed forecasts and optionally phrase each update with Liquid AI."""

import asyncio
import json
import logging
import os
from pathlib import Path
import sys
from time import monotonic

from homeassistant.helpers.storage import Store

from .plan_narrator import MODEL_NAME
from .plan_story import activity_runs, built_in_story, finite_number, narration_focus, plan_story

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


def runtime_requirement():
    from packaging.tags import sys_tags

    for tag in sys_tags():
        if tag.platform in _WHEELS:
            suffix, checksum = _WHEELS[tag.platform]
            return ('llama-cpp-python @ https://github.com/abetlen/llama-cpp-python/releases/download/'
                    f'v{_VERSION}/llama_cpp_python-{_VERSION}-py3-none-{suffix}.whl#sha256={checksum}')
    return None


class PlanJournal:
    def __init__(self, hass, zone, notify):
        self.hass = hass
        self.zone = zone
        self.notify = notify
        self.store = Store(hass, 1, 'nibe_f750.plan_journal')
        self.entries = []
        self._previous_plan = None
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
            last = self.entries[0] if self.entries else {}
            story = plan_story(forecast, runs, self.zone, active, inline_allowed, self._previous_plan,
                               last.get('focus'), last.get('text'))
            self._previous_plan = (timestamp, runs) if runs else None
            text, focus = built_in_story(story)
            entry = {'time': timestamp, 'text': text, 'narrated': False, 'focus': focus}
            self.entries = [entry]
            self._pending = (entry, story if runs and active else None)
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
                        self.notify()
                    if history != self.entries:
                        await self._save()
            except Exception:
                _LOGGER.warning('Could not restore the current NIBE plan message', exc_info=True)
        while self._pending is not None:
            entry, story = self._pending
            self._pending = None
            await self._save()
            if story and monotonic() >= self._retry_after and self._pending is None:
                try:
                    if self._model is None:
                        self._model = await self._prepare()
                    if self._model is not None and self._pending is None:
                        reply = json.loads(await self._run('narrate', self._model, 60, story))
                        if focus := narration_focus(reply, story):
                            if self.entries and self.entries[0] is entry:
                                self.entries = [{**entry, 'text': reply, 'narrated': True, 'focus': focus}]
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
