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
from _nibe_test.plan_story import activity_runs, built_in_story, narration_focus, plan_story, window_price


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
    ], 'inline_plan': {'activity': [{'start': start + 600, 'end': start + 900, 'action': 'heat'}]}}


def schedule(*blocks, start=START, **details):
    steps = []
    cursor = start
    for action, minutes, price, readings in blocks:
        end = cursor + minutes * 60
        steps.append({'start': cursor, 'end': end, 'action': action, 'price': price, **readings})
        cursor = end
    return {'generated_at': start, 'horizon_end': cursor, 'currency': 'SEK', 'steps': steps, **details}


def narrative(sample, previous=None, inline_allowed=False, last_text=None):
    return plan_story(sample, activity_runs(sample), ZONE, True, inline_allowed, previous, last_text=last_text)


class JournalFacts(unittest.TestCase):
    def assert_general_timing(self, text):
        self.assertNotRegex(text, r'\b\d{1,2}:\d{2}\b|\b\d+(?:-| )minutes?\b')

    def test_native_intervals_and_blocked_inline_candidate(self):
        sample = forecast()
        runs = activity_runs(sample)
        self.assertEqual(runs[1], (START + 300, START + 1800, 'off'))
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'maintain')
        self.assertIn('this afternoon', text)
        self.assertIn('backup heater turned off', text)
        self.assertNotIn('hot water', text)
        self.assert_general_timing(text)
        self.assertEqual(narration_focus(text, story), focus)
        self.assertIsNone(narration_focus(text.replace('turned off', 'turned on'), story))
        self.assertIsNone(narration_focus(text + ' I’ll run at full speed.', story))

    def test_price_peak_narration_uses_weighted_prices_and_optional_weather(self):
        sample = schedule(('off', 15, 6, {'outdoor': -5}), ('off', 45, 4, {'outdoor': -3}),
                          ('heat', 60, 1.2, {'outdoor': -1}))
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'coast')
        self.assertEqual(window_price(sample['steps'], START, START + 3600.), 4.5)
        self.assertRegex(text, r'power gets cheaper|power is cheaper')
        self.assertIn('Milder weather is expected this afternoon', text)
        self.assert_general_timing(text)
        self.assertNotIn('hot water', text)
        self.assertTrue(all(route[0] == 'greeting' for route in story['routes']))
        self.assertEqual(narration_focus(text, story), 'coast')
        self.assertIsNone(narration_focus(text.replace('pricier stretch', 'daily maximum'), story))
        sample['steps'][2]['price'] = 8
        self.assertEqual(built_in_story(narrative(sample))[1], 'rest')

    def test_continuing_to_heat_can_explain_the_tested_comfort_tradeoff(self):
        sample = schedule(('heat', 60, 4, {'room1': 19.2, 'room2': 19.1}),
                          ('heat', 120, 1, {'room1': 19.5, 'room2': 19.4}),
                          model={'room_min_c': 19}, planning={'heat_balance': {
                              'selected': {'coldest_room_c': 19.1, 'first_command': {'action': 'heat'}},
                              'coast': {'coldest_room_c': 18.4},
                          }})
        text, focus = built_in_story(narrative(sample))
        self.assertEqual(focus, 'tradeoff')
        self.assertIn('waited', text)
        self.assertIn('below our usual minimum', text)
        self.assertIn('keep heating through the pricier stretch', text)
        sample['planning']['heat_balance']['reference_before_coast_ventilation'] = True
        self.assertNotIn('tradeoff', narrative(sample)['topics'])

    def test_moving_a_future_heat_window_can_support_the_strategy(self):
        previous = schedule(('off', 75, 1, {}), ('heat', 45, 1, {}), ('off', 180, 1, {}), start=START-900)
        sample = schedule(('off', 120, 1, {}), ('heat', 45, 1, {}), ('off', 90, 1, {}))
        text, focus = built_in_story(narrative(sample, (previous['generated_at'], activity_runs(previous))))
        self.assertEqual(focus, 'rest')
        self.assertIn('later than in my previous plan', text)
        self.assertIn('this afternoon', text)
        self.assert_general_timing(text)

    def test_hot_water_only_periods_are_neither_narrated_nor_used_as_price_coasting_evidence(self):
        sample = schedule(('dhw', 60, 4., {}), ('heat', 50, .6, {}),
                          dhw_deadline_shortfall_c=3., journal_context={
                              'compressor_hz': 85., 'available_hz': 85., 'priority': 'Hot water'},
                          inline_plan={'activity': [{'start': START, 'action': 'dhw'}]})
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'rest')
        self.assertRegex(text, r'heating again this afternoon|get back to heating this afternoon')
        self.assert_general_timing(text)
        self.assertNotRegex(str(story).lower(), r'hot.water|tank|top.up|backup heat|full speed')

    def test_afternoon_without_off_activity_never_promises_coasting(self):
        start = datetime(2026, 12, 3, 10, tzinfo=ZONE).timestamp()
        sample = schedule(('heat', 180, 2., {}), ('heat', 60, 2., {}), ('heat', 120, 2., {}), start=start)
        middle = sample['steps'][1]
        middle['activity'] = [{'start': middle['start'], 'end': middle['end'], 'action': 'dhw'}]
        sample['journal_context'] = {'current_price': 2., 'compressor_hz': 85., 'available_hz': 85.,
                                     'priority': 'Heating', 'outside_c': 3.}
        runs = activity_runs(sample)
        self.assertEqual([run[2] for run in runs], ['heat', 'dhw', 'heat'])
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertEqual(focus, 'maintain')
        self.assertIn('2 kr/kWh', text)
        self.assertNotRegex(str(story).lower(), r'coast|ease off|compressor a rest|hot.water')

    def test_activity_is_clipped_to_its_forecast_slot_and_an_empty_list_stays_empty(self):
        sample = schedule(('heat', 15, 2., {}), ('heat', 15, 2., {}), ('off', 60, 2., {'activity': []}))
        sample['steps'][0]['activity'] = [{'start': START, 'end': START + 3600., 'action': 'off'}]
        self.assertEqual(activity_runs(sample), [(START, START + 900., 'off'), (START + 900., START + 1800., 'heat')])
        self.assertNotIn('coast', built_in_story(narrative(sample))[0])

    def test_price_note_is_required_and_reflects_the_days_range(self):
        sample = schedule(('heat', 90, 2., {}))
        for context, expected in (
            ({'current_price': 3., 'today_low_price': 2.9, 'today_high_price': 3.1}, ('3 kr/kWh', 'fairly steady')),
            ({'current_price': 4.9, 'today_low_price': 1.8, 'today_high_price': 5.}, ('4.9 kr/kWh', 'near the high end', '1.8 to 5')),
            ({'current_price': 1.9, 'today_low_price': 1.8, 'today_high_price': 5.}, ('1.9 kr/kWh', 'near the cheaper end', '1.8 to 5')),
        ):
            sample['journal_context'] = context
            story = narrative(sample)
            self.assertTrue(all(route[:3] == ('greeting', 'maintain', 'rate') for route in story['routes']))
            for sentence in story['topics']['rate']:
                for phrase in expected:
                    self.assertIn(phrase, sentence)
            self.assert_general_timing(built_in_story(story)[0])
        sample['journal_context'] = {'current_price': 3.}
        text, _ = built_in_story(narrative(sample))
        self.assertIn('3 kr/kWh', text)
        self.assertNotRegex(text, r'steady today|move around today|high end|cheaper end')

    def test_steady_part_load_and_comfort_warning_can_be_the_strategy(self):
        steady = schedule(('heat', 150, 2., {'space_heating_minutes': 150., 'space_high_minutes': 0.}),
                          planning={'selected_strategy': 'price-aware steady'})
        steady_text, focus = built_in_story(narrative(steady))
        self.assertEqual(focus, 'steady')
        self.assertRegex(steady_text, r'steadier heating run this afternoon|heating ticking over this afternoon')
        cold = schedule(('heat', 120, 4, {'room1': 18.2, 'room2': 19}), model={'room_min_c': 19})
        story = narrative(cold)
        self.assertEqual(built_in_story(story)[1], 'comfort')
        self.assertEqual(built_in_story(story)[0].count('18.2 °C'), 1)

    def test_evening_plan_names_the_actual_overnight_run_and_room_trend(self):
        evening = datetime(2026, 12, 14, 22, 30, tzinfo=ZONE).timestamp()
        sample = schedule(('dhw', 40, 3.23, {}),
                          ('heat', 110, 3., {'space_heating_minutes': 110., 'space_high_minutes': 0.,
                                             'room1': 19.9, 'room2': 20.1}),
                          ('heat', 245, 2.5, {'space_heating_minutes': 245., 'space_high_minutes': 0.,
                                              'room1': 19.5, 'room2': 19.7}),
                          start=evening, planning={'selected_strategy': 'price-aware steady'},
                          journal_context={'current_price': 3.23, 'priority': 'Hot water'})
        text, focus = built_in_story(narrative(sample))
        self.assertEqual(focus, 'steady')
        self.assertRegex(text, r'steadier heating run overnight|heating ticking over overnight')
        self.assertIn('drop to about 19.5 °C', text)
        self.assertIn('3.2 kr/kWh', text)
        self.assertNotRegex(text, r'hot water|loses warmth|rooms steady')
        self.assert_general_timing(text)

    def test_steady_strategy_label_cannot_promise_a_gentle_run(self):
        sample = schedule(('heat', 120, 2., {'space_heating_minutes': 120., 'space_high_minutes': 120.}),
                          planning={'selected_strategy': 'price-aware steady'})
        story = narrative(sample)
        self.assertEqual(built_in_story(story)[1], 'maintain')
        self.assertTrue(all('this afternoon' in line for line in story['topics']['maintain']))
        self.assertNotRegex(str(story), r'ticking over|lower output|steadier')

    def test_repeated_local_hour_still_reads_as_overnight(self):
        first = datetime(2026, 10, 25, 2, 0, tzinfo=ZONE, fold=0).timestamp()
        sample = {'generated_at': first, 'steps': [
            {'start': first, 'end': first + 3600, 'action': 'heat'},
            {'start': first + 3600, 'end': first + 7200, 'action': 'off'},
        ]}
        text = built_in_story(narrative(sample))[0]
        self.assertIn('overnight', text)
        self.assert_general_timing(text)

    def test_morning_update_mentions_live_speed_afternoon_pace_and_tomorrow_prices(self):
        start = datetime(2026, 12, 3, 8, tzinfo=ZONE).timestamp()
        sample = schedule(('heat', 240, 3., {'space_heating_minutes': 240., 'space_high_minutes': 240., 'space_heat_kwh': 14.,
                                             'hz': 92., 'room1': 20., 'room2': 19.8}),
                          ('heat', 180, 5.2, {'space_heating_minutes': 180., 'space_high_minutes': 0., 'space_heat_kwh': 6.,
                                              'hz': 45., 'room1': 19.8, 'room2': 19.5}),
                          start=start, model={'room_min_c': 19.}, journal_context={'available_hz': 92., 'compressor_hz': 91., 'priority': 'Heating',
                                                        'outside_c': -5., 'current_price': 3., 'today_price': 4.,
                                                        'tomorrow_price': 1.6})
        story = narrative(sample)
        text, focus = built_in_story(story)
        self.assertRegex(text, r'^(Good morning!|Morning!|Hey, good morning!)')
        self.assertEqual(focus, 'shift')
        for expected in ('full speed right now', 'about half speed', 'this afternoon', 'cheaper',
                         '3 kr/kWh', 'stay at or above 19 °C'):
            self.assertIn(expected, text)
        self.assertRegex(text, r'Tomorrow’s electricity looks cheaper|power looks cheaper tomorrow')
        self.assertTrue(all(route[:2] == ('greeting', 'shift') for route in story['routes']))
        self.assert_general_timing(text)
        self.assertEqual(narration_focus(text, story), 'shift')
        next_story = narrative(sample, last_text=text)
        alternate, _ = built_in_story(next_story)
        self.assertNotEqual(alternate.split('!')[0], text.split('!')[0])
        self.assertTrue(all(variant not in text for variant in next_story['topics']['shift']))
        sample.update(tomorrow_unavailable=True, journal_context={**sample['journal_context'], 'compressor_hz': None})
        update, _ = built_in_story(narrative(sample))
        self.assertNotIn('Tomorrow', update)
        self.assertNotIn('full speed right now', update)
        sample['steps'][1]['space_heat_kwh'] = 11.
        self.assertNotEqual(built_in_story(narrative(sample))[1], 'shift')

    def test_strategy_explains_heating_before_an_expensive_stretch_and_resuming_after(self):
        sample = schedule(('heat', 60, 2., {'room1': 20.1, 'room2': 19.7}),
                          ('off', 240, 4.5, {'room1': 19.6, 'room2': 19.2}),
                          ('heat', 90, 2., {'room1': 19.9, 'room2': 19.5}), model={'room_min_c': 19.})
        text, focus = built_in_story(narrative(sample))
        self.assertEqual(focus, 'shift')
        self.assertIn('let the house coast', text)
        self.assertIn('stay at or above 19 °C', text)
        self.assertIn('pick up again this evening when power is cheaper', text)
        self.assert_general_timing(text)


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

    async def test_worker_can_skip_details_while_keeping_strategy_and_prices(self):
        async def run(action, model, timeout, story):
            route = ('greeting', 'coast', 'rate', 'outlook')
            self.assertIn(route, story['routes'])
            return json.dumps(' '.join(story['topics'][name][-1] for name in route)).encode()

        self.journal._run = run
        sample = schedule(('off', 45, 4, {'outdoor': -5.}), ('heat', 90, .6, {'outdoor': 0.}),
                          journal_context={'current_price': 4., 'today_price': 3., 'tomorrow_price': 1.5})
        self.journal.capture(sample, True, False)
        await self.journal._task
        self.assertEqual(len(self.journal.entries), 1)
        self.assertTrue(self.journal.entries[0]['narrated'])
        self.assertEqual(self.journal.entries[0]['focus'], 'coast')
        self.assertIn('kr/kWh', self.journal.entries[0]['text'])
        self.assertNotIn('Milder weather', self.journal.entries[0]['text'])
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
