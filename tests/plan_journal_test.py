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
from _nibe_test.plan_story import activity_runs, built_in_story, narration_focus, plan_story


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


def schedule(*blocks, start=START, **details):
    steps = []
    cursor = start
    for action, minutes, price, readings in blocks:
        end = cursor + minutes * 60
        steps.append({'start': cursor, 'end': end, 'action': action, 'price': price, **readings})
        cursor = end
    return {'generated_at': start, 'horizon_end': cursor, 'currency': 'SEK', 'steps': steps, **details}


def narrative(sample, previous=None, last_focus=None, inline_allowed=False):
    return plan_story(sample, activity_runs(sample), ZONE, True, inline_allowed, previous, last_focus)


class JournalFacts(unittest.TestCase):
    def test_native_intervals_and_blocked_inline_candidate(self):
        sample = forecast()
        runs = activity_runs(sample)
        self.assertEqual(runs[1], (START + 300, START + 1800, 'off'))
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'backup')
        self.assertIn('12:45', text)
        self.assertIn('backup heater turned off', text)
        self.assertIn('12:30', text)  # The hot-water detail supports the backup decision.
        self.assertEqual(narration_focus(text, story), focus)
        self.assertIsNone(narration_focus(text.replace('turned off', 'turned on'), story))
        self.assertIsNone(narration_focus(text + ' I’ll run at full speed.', story))

    def test_price_peak_narration_uses_weighted_prices_and_optional_weather(self):
        sample = schedule(('off', 15, 6, {'outdoor': -5}), ('off', 45, 4, {'outdoor': -3}),
                          ('heat', 60, 1.2, {'outdoor': -1}))
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'prices')
        for expected in ('13:00', '4.50 SEK/kWh', '1.20', 'pricier stretch'):
            self.assertIn(expected, text)
        self.assertNotIn('hot water', text)
        self.assertNotIn('Hey', text)
        self.assertIn(('prices',), story['routes'])
        self.assertNotIn(('weather',), story['routes'])
        self.assertEqual(narration_focus(story['topics']['prices'][1], story), 'prices')
        self.assertIsNone(narration_focus(text.replace('4.50', '4.40'), story))
        sample['steps'][2]['price'] = 8
        self.assertIn('when power costs more', built_in_story(narrative(sample))[0])

    def test_continuing_to_heat_can_explain_the_tested_comfort_tradeoff(self):
        sample = schedule(('heat', 90, 4, {'room1': 19.2, 'room2': 19.1}),
                          model={'room_min_c': 19}, planning={'heat_balance': {
                              'selected': {'coldest_room_c': 19.1, 'first_command': {'action': 'heat'}},
                              'coast': {'coldest_room_c': 18.4},
                          }})
        text, focus = built_in_story(narrative(sample))
        self.assertEqual(focus, 'tradeoff')
        self.assertIn('18.4 °C', text)
        self.assertIn('19.1 °C', text)
        sample['planning']['heat_balance']['reference_before_coast_ventilation'] = True
        self.assertNotIn('tradeoff', narrative(sample)['topics'])

    def test_moving_a_future_heat_window_changes_the_lead(self):
        previous = schedule(('off', 75, 1, {}), ('heat', 45, 1, {}), ('off', 180, 1, {}), start=START-900)
        sample = schedule(('off', 120, 1, {}), ('heat', 45, 1, {}), ('off', 90, 1, {}))
        text, focus = built_in_story(narrative(sample, (previous['generated_at'], activity_runs(previous))))
        self.assertEqual(focus, 'change')
        self.assertIn('13:00', text)
        self.assertIn('14:00', text)

    def test_a_significant_charge_leads_with_hot_water_and_resuming_heat(self):
        sample = schedule(('dhw', 25, .6, {}), ('heat', 50, .6, {}))
        text, focus = built_in_story(narrative(sample))
        self.assertEqual(focus, 'water')
        self.assertIn('25-minute turn until 12:25', text)
        self.assertIn('turn back to the house', text)
        self.assertNotIn('weather', text)

    def test_comparable_plans_can_change_focus_without_repeating_the_room_warning(self):
        sample = schedule(('off', 45, 4, {}), ('dhw', 25, .6, {}), ('heat', 30, .6, {}))
        self.assertEqual(built_in_story(narrative(sample))[1], 'prices')
        self.assertEqual(built_in_story(narrative(sample, last_focus='prices'))[1], 'water')
        cold = schedule(('heat', 120, 4, {'room1': 18.2, 'room2': 19}), model={'room_min_c': 19})
        story = narrative(cold)
        self.assertEqual(story['routes'], [('comfort',)])
        self.assertEqual(built_in_story(story)[0].count('18.2 °C'), 1)

    def test_repeated_local_hour_is_disambiguated(self):
        first = datetime(2026, 10, 25, 2, 0, tzinfo=ZONE, fold=0).timestamp()
        sample = {'generated_at': first, 'steps': [
            {'start': first, 'end': first + 3600, 'action': 'heat'},
            {'start': first + 3600, 'end': first + 7200, 'action': 'off'},
        ]}
        text = built_in_story(narrative(sample))[0]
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

    async def test_worker_may_choose_a_different_lead_and_skip_details(self):
        async def run(action, model, timeout, story):
            self.assertIn(('water',), story['routes'])
            return json.dumps(story['topics']['water'][1]).encode()

        self.journal._run = run
        sample = schedule(('off', 45, 4, {}), ('dhw', 25, .6, {}), ('heat', 30, .6, {}))
        self.journal.capture(sample, True, False)
        await self.journal._task
        self.assertEqual(len(self.journal.entries), 1)
        self.assertTrue(self.journal.entries[0]['narrated'])
        self.assertEqual(self.journal.entries[0]['focus'], 'water')
        self.assertNotIn('SEK/kWh', self.journal.entries[0]['text'])
        self.assertEqual(Store.other['nibe_f750.plan_journal']['entries'], self.journal.entries)

    async def test_a_late_narration_does_not_replace_a_newer_plan(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def run(action, model, timeout, story):
            started.set()
            await finish.wait()
            return json.dumps(built_in_story(story)[0]).encode()

        self.journal._run = run
        self.journal.capture(forecast(), True, False)
        await asyncio.wait_for(started.wait(), 1)
        self.journal.capture(forecast(START + 900), False, False)
        self.assertFalse(self.journal.entries[0]['narrated'])
        finish.set()
        await self.journal._task
        self.assertEqual([(entry['time'], entry['narrated']) for entry in self.journal.entries], [(START + 900, False)])
        self.assertIn('Here’s what I’d do if Smart Control were active.', self.journal.entries[0]['text'])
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
