"""Protect journal accuracy, fallback and separation from existing HA state."""

import asyncio
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from integration_test import Store, runtime
from _nibe_test.plan_journal import activity_runs, plan_sentences, valid_narration


ZONE = ZoneInfo('Europe/Stockholm')
START = datetime(2026, 12, 3, 12, tzinfo=ZONE).timestamp()
REASON = 'Balancing electricity price, stored heat and indoor comfort'


def forecast(start=START):
    return {'generated_at': start, 'currency': 'SEK', 'message': REASON, 'steps': [
        {'start': start, 'end': start + 900, 'action': 'heat', 'price': 3.21, 'activity': [
            {'start': start, 'end': start + 300, 'action': 'heat'},
            {'start': start + 300, 'end': start + 900, 'action': 'off'},
        ]},
        {'start': start + 900, 'end': start + 1800, 'action': 'off', 'price': 2.98},
        {'start': start + 1800, 'end': start + 2700, 'action': 'dhw', 'price': 1.28},
    ], 'inline_plan': {'windows': [{'start': start + 2700}]}}


class JournalFacts(unittest.TestCase):
    def test_native_intervals_price_explanation_and_inline_candidate(self):
        sample = forecast()
        runs = activity_runs(sample)
        self.assertEqual(runs[1], (START + 300, START + 1800, 'off', 3.21))
        sentences = plan_sentences(sample, runs, ZONE, True, False, 0)
        text = ' '.join(s[0] for s in sentences)
        for expected in ('12:05', '12:30', '12:45', 'get some hot water ready for you',
                         'switched off in Smart Control', 'the warmth the house already has'):
            self.assertIn(expected, text)
        self.assertNotIn('by then', text)  # The first switch is within the same price slot.
        self.assertTrue(valid_narration(text, sentences))
        self.assertTrue(valid_narration(' '.join(s[-1] for s in sentences), sentences))
        self.assertFalse(valid_narration(text.replace('12:05', '12:15'), sentences))
        self.assertFalse(valid_narration(text.replace('switched off', 'switched on'), sentences))
        self.assertFalse(valid_narration(text + ' The compressor will run at full speed.', sentences))

    def test_cold_and_price_comments_are_supported_by_the_forecast(self):
        night = datetime(2026, 12, 3, 22, tzinfo=ZONE).timestamp()
        sample = forecast(night)
        sample['steps'][0].pop('activity')
        sample['steps'][0]['outdoor'] = -3
        def narrative():
            return ' '.join(s[0] for s in plan_sentences(sample, activity_runs(sample), ZONE, True, True, 0))
        self.assertIn('chilly tonight', narrative())
        self.assertIn('Power looks cheaper by then.', narrative())
        sample['steps'][0]['outdoor'] = 7
        sample['steps'][1]['price'] = 4
        self.assertNotIn('chilly tonight', narrative())
        self.assertIn('Power looks pricier by then.', narrative())

    def test_repeated_local_hour_is_disambiguated(self):
        first = datetime(2026, 10, 25, 2, 0, tzinfo=ZONE, fold=0).timestamp()
        sample = {'generated_at': first, 'steps': [
            {'start': first, 'end': first + 3600, 'action': 'heat'},
            {'start': first + 3600, 'end': first + 7200, 'action': 'off'},
        ]}
        text = ' '.join(s[0] for s in plan_sentences(sample, activity_runs(sample), ZONE, True, True, 0))
        self.assertIn('until 02:00 CET', text)


class JournalLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Store.saved = {'enabled': True, 'last_cycle': 123}
        Store.other = {'nibe_f750.learning': {'revision': 15}}
        self.notifications = []
        self.journal = runtime.PlanJournal(SimpleNamespace(
            async_create_background_task=lambda coroutine, name: asyncio.create_task(coroutine, name=name)
        ), ZONE, lambda: self.notifications.append(True))
        self.journal._prepare = AsyncMock(return_value=Path('test-model.gguf'))

    async def asyncTearDown(self):
        await self.journal.async_stop()

    async def test_unavailable_runtime_uses_template_and_only_own_storage(self):
        self.journal._prepare.side_effect = OSError('Model download unavailable')
        with self.assertLogs('_nibe_test.plan_journal', level='WARNING'):
            self.journal.capture(forecast(), True, False)
            self.assertEqual(len(self.journal.entries), 1)
            await self.journal._task
        self.journal.capture(forecast(START + 900), True, False)
        await self.journal._task
        self.journal._prepare.assert_awaited_once()
        self.assertEqual(len(self.journal.entries), 1)
        self.assertFalse(self.journal.entries[0]['narrated'])
        self.assertEqual(Store.saved, {'enabled': True, 'last_cycle': 123})
        self.assertEqual(Store.other['nibe_f750.learning'], {'revision': 15})
        self.assertEqual(Store.other['nibe_f750.plan_journal']['entries'], self.journal.entries)

    async def test_startup_keeps_only_the_latest_old_message(self):
        current = {'time': START, 'text': 'Last update', 'narrated': True}
        older = {'time': START - 900, 'text': 'An earlier update', 'narrated': True}
        Store.other['nibe_f750.plan_journal'] = {'entries': [current, older]}
        self.journal.start()
        await self.journal._task
        self.assertEqual(self.journal.entries, [current])
        self.assertEqual(Store.other['nibe_f750.plan_journal'], {'entries': [current]})
        self.journal._prepare.assert_not_awaited()

    async def test_same_plan_uses_different_openers_when_the_current_message_is_replaced(self):
        async def run(action, model, timeout, request):
            return json.dumps(' '.join(choices[-1] for choices in request['sentences'])).encode()

        self.journal._run = run
        openings = []
        for step in range(6):
            sample = forecast()
            sample['generated_at'] += step
            self.journal.capture(sample, True, False)
            await self.journal._task
            self.assertEqual(len(self.journal.entries), 1)
            self.assertTrue(self.journal.entries[0]['narrated'])
            openings.append(self.journal.entries[0]['text'].split('12:05')[0])
            self.assertEqual(Store.other['nibe_f750.plan_journal']['entries'], self.journal.entries)
        self.assertEqual(len(set(openings)), len(openings))

    async def test_a_late_narration_does_not_replace_a_newer_plan(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def run(action, model, timeout, request):
            started.set()
            await finish.wait()
            return json.dumps(' '.join(choices[-1] for choices in request['sentences'])).encode()

        self.journal._run = run
        self.journal.capture(forecast(), True, False)
        await asyncio.wait_for(started.wait(), 1)
        self.journal.capture(forecast(START + 900), False, False)
        self.assertFalse(self.journal.entries[0]['narrated'])
        finish.set()
        await self.journal._task
        self.assertEqual([(entry['time'], entry['narrated']) for entry in self.journal.entries], [(START + 900, False)])
        self.assertIn('preview of what I’d do', self.journal.entries[0]['text'])
        self.assertEqual(Store.other['nibe_f750.plan_journal']['entries'], self.journal.entries)

    async def test_unloading_cancels_and_reaps_the_worker(self):
        started = asyncio.Event()
        wait = asyncio.Event()

        class Worker:
            returncode = None

            async def communicate(self, data=None):
                started.set()
                await wait.wait()
                return b'', b''

            def kill(self):
                self.returncode = -9
                wait.set()

        worker = Worker()
        with patch('asyncio.create_subprocess_exec', AsyncMock(return_value=worker)):
            self.journal.capture(forecast(), True, False)
            await asyncio.wait_for(started.wait(), 1)
            await self.journal.async_stop()
        self.assertEqual(worker.returncode, -9)
        self.assertFalse(self.journal.entries[0]['narrated'])
        self.assertEqual(self.notifications, [])


if __name__ == '__main__':
    unittest.main()
