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
    ], 'planning': {'heat_balance': {'coast': {'coldest_room_c': 18.5}, 'selected': {'coldest_room_c': 19.1}}},
        'inline_plan': {'windows': [{'start': start + 2700}]}}


class JournalFacts(unittest.TestCase):
    def test_native_intervals_price_explanation_and_inline_candidate(self):
        sample = forecast()
        runs = activity_runs(sample)
        self.assertEqual(runs[1], (START + 300, START + 1800, 'off', 3.21))
        sentences = plan_sentences(sample, runs, [(START, START + 10, 'off', 3.21)], ZONE, True, False)
        text = ' '.join(s[0] for s in sentences)
        for expected in ('12:05', '12:30', '12:45', '3.21 SEK/kWh', '18.5 °C', '19.1 °C',
                         'My previous plan', 'inline heat was blocked', 'stored in the house'):
            self.assertIn(expected, text)
        self.assertTrue(valid_narration(text, sentences))
        self.assertTrue(valid_narration(' '.join(s[-1] for s in sentences), sentences))
        self.assertFalse(valid_narration(text.replace('3.21 SEK/kWh', '2.98 SEK/kWh'), sentences))
        self.assertFalse(valid_narration(text.replace('was blocked', 'was allowed'), sentences))
        self.assertFalse(valid_narration(text + ' The compressor will run at full speed.', sentences))

    def test_repeated_local_hour_is_disambiguated(self):
        first = datetime(2026, 10, 25, 2, 0, tzinfo=ZONE, fold=0).timestamp()
        sample = {'generated_at': first, 'steps': [
            {'start': first, 'end': first + 3600, 'action': 'heat'},
            {'start': first + 3600, 'end': first + 7200, 'action': 'off'},
        ]}
        text = ' '.join(s[0] for s in plan_sentences(sample, activity_runs(sample), [], ZONE, True, True))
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
        self.assertFalse(self.journal.entries[0]['narrated'])
        self.assertEqual(Store.saved, {'enabled': True, 'last_cycle': 123})
        self.assertEqual(Store.other['nibe_f750.learning'], {'revision': 15})
        self.assertEqual(Store.other['nibe_f750.plan_journal']['entries'], self.journal.entries)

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
        self.assertEqual([(entry['time'], entry['narrated']) for entry in self.journal.entries],
                         [(START + 900, False), (START, True)])
        self.assertIn('forecast preview', self.journal.entries[0]['text'])
        self.assertIn('My plan is', self.journal.entries[1]['text'])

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
