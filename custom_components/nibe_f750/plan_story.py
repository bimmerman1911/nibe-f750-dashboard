"""Summarise the existing plan as a note from the heat pump."""

from datetime import datetime
from math import isfinite
import re

_ACTIVITY = {'heat', 'off', 'dhw'}
_WAITING = {
    'Fresh room and tank readings are needed for predictions': 'I’m waiting for fresh readings before I can plan ahead.',
    'Fresh reported compressor frequency limit is needed': 'I’m waiting to hear how much compressor speed is available before I plan ahead.',
    'No continuous known-price and weather interval is available': 'I’m waiting for a stretch with both electricity prices and a weather forecast.',
    'Hourly weather entity unavailable': 'I’m waiting for the weather forecast before I can plan ahead.',
    'Timestamped Nord Pool prices unavailable or multiple price integrations found': 'I’m waiting for a usable set of electricity prices.',
}
_PACE = {'high': 'run near full speed', 'half': 'run at about half speed', 'gentle': 'run more gently'}
_PREFIXES = {'greeting', 'preview'}


def finite_number(value):
    return type(value) in (float, int) and isfinite(value)


def activity_runs(forecast):
    """Use the chart's activity labels and clip each event to its own forecast slot."""
    runs = []
    timestamp = forecast['generated_at']
    for row in forecast.get('steps', ()):
        left, right = row.get('start'), row.get('end')
        if not (finite_number(left) and finite_number(right) and max(left, timestamp) < right):
            continue
        activity = row.get('activity')
        parts = []
        for event in activity if isinstance(activity, list) else (row,):
            start, end, action = (event.get(k) for k in ('start', 'end', 'action'))
            if not (finite_number(start) and finite_number(end) and action in _ACTIVITY):
                continue
            start, end = max(start, left, timestamp), min(end, right)
            if end > start:
                parts.append((start, end, action))
        cursor = max(left, timestamp)
        for start, end, action in sorted(parts, key=lambda part: part[0]):
            if start < cursor - .001 or end <= cursor:
                continue
            start = max(start, cursor)
            cursor = end
            if runs and runs[-1][2] == action and abs(runs[-1][1] - start) < 1:
                runs[-1] = (runs[-1][0], end, action)
            else:
                runs.append((start, end, action))
    return runs


def window_price(steps, start, end, *, min_coverage=.95):
    weighted = covered = 0.
    for row in steps:
        a, b, price = (row.get(k) for k in ('start', 'end', 'price'))
        if all(finite_number(value) for value in (a, b, price)):
            seconds = max(0., min(end, b) - max(start, a))
            weighted += price * seconds
            covered += seconds
    return weighted / covered if covered > 0 and covered >= (end - start) * min_coverage else None


def period(timestamp, now, zone):
    local = datetime.fromtimestamp(timestamp, zone)
    today = datetime.fromtimestamp(now, zone).date()
    days = (local.date() - today).days
    if days > 1:
        return 'later in the outlook'
    if local.hour < 6:
        return 'overnight'
    part = 'morning' if local.hour < 12 else 'afternoon' if local.hour < 17 else 'evening'
    return f'{"tomorrow" if days else "this"} {part}'


def run_period(run, now, zone):
    """Describe a forecast span in local time, including runs across midnight."""
    start, end, _ = run
    first = datetime.fromtimestamp(start, zone)
    last = datetime.fromtimestamp(end, zone)
    if first.date() == datetime.fromtimestamp(now, zone).date() and first.hour >= 21:
        return 'overnight' if last.date() > first.date() and last.hour >= 1 else 'tonight'
    return period(start, now, zone)


def greetings(now, zone, last_text):
    hour = datetime.fromtimestamp(now, zone).hour
    if 5 <= hour < 12:
        choices = ('Good morning!', 'Morning!', 'Hey, good morning!')
    elif 17 <= hour < 23:
        choices = ('Good evening!', 'Evening!', 'Hi there!')
    else:
        choices = ('Hi there!', 'Hey!', 'Hello!')
    return tuple(text for text in choices if not (last_text or '').startswith(text))


def thermal_pace(steps, now, end, available):
    """Group sustained space-heating speeds so short transitions stay out of the story."""
    phases = []
    for row in steps:
        a, b = row.get('start'), row.get('end')
        if not (finite_number(a) and finite_number(b) and now <= a < b <= end):
            continue
        minutes, high, hz = (row.get(key) for key in ('space_heating_minutes', 'space_high_minutes', 'hz'))
        if not finite_number(minutes) or minutes < .8 * (b - a) / 60.:
            continue
        limit = row.get('ventilation_max_hz', available)
        if finite_number(high) and high >= .8 * minutes:
            pace = 'high'
        elif (finite_number(high) and high <= .2 * minutes and finite_number(limit) and limit > 0
              and finite_number(hz) and row.get('action') == 'heat' and .4 <= hz / limit <= .62):
            pace = 'half'
        elif finite_number(high) and high <= .2 * minutes:
            pace = 'gentle'
        else:
            continue
        if phases and phases[-1][2] == pace and abs(phases[-1][1] - a) < 1.:
            phases[-1] = (phases[-1][0], b, pace)
        else:
            phases.append((a, b, pace))
    return [phase for phase in phases if phase[1] - phase[0] >= 2700.]


def notably_different(a, b):
    return (finite_number(a) and finite_number(b)
            and abs(a - b) >= max(.25, .15 * max(abs(a), abs(b))))


def electricity_note(context):
    rate = context.get('current_price')
    if not finite_number(rate):
        return ()
    price = f'{round(rate, 1) or 0.:g}'
    low, high = context.get('today_low_price'), context.get('today_high_price')
    if not (finite_number(low) and finite_number(high) and low <= rate <= high):
        return (f'Electricity’s around {price} kr/kWh.', f'Power is going for about {price} kr/kWh.')
    if not notably_different(low, high):
        return (f'Prices are fairly steady today, with electricity around {price} kr/kWh.',
                f'Power is about {price} kr/kWh, and the price stays fairly steady across the day.')
    fraction = (rate - low) / (high - low)
    level = 'near the cheaper end' if fraction <= .25 else 'near the high end' if fraction >= .75 else 'around the middle'
    lower = f'{round(low, 1) or 0.:g}'
    upper = f'{round(high, 1) or 0.:g}'
    return (
        f'Electricity’s around {price} kr/kWh, {level} for today. Prices range from about {lower} to {upper} kr/kWh over the day.',
        f'Prices move around today, from about {lower} to {upper} kr/kWh. We’re {level} at about {price} kr/kWh.',
    )


def live_note(context):
    hz, limit = context.get('compressor_hz'), context.get('available_hz')
    if context.get('defrosting'):
        return 'I’m clearing frost just now.'
    if not finite_number(hz) or hz < 0 or context.get('priority') == 'Hot water':
        return ''
    if hz == 0:
        return 'I’m giving the compressor a rest right now.'
    if finite_number(limit) and limit > 0:
        if hz >= .95 * limit:
            return 'I’m running at full speed right now.'
        if hz >= .85 * limit:
            return 'I’m running near full speed right now.'
        if .4 <= hz / limit <= .62:
            return 'I’m running at about half speed right now.'
    return 'I’m heating the house right now.' if context.get('priority') == 'Heating' else ''


def coldest_room(steps, start, end):
    """Use a comfort claim only for a stretch with a continuous room forecast."""
    temperatures = []
    cursor = start
    for row in steps:
        if row['end'] <= start or row['start'] >= end:
            continue
        if row['start'] > cursor + 1. or not all(finite_number(row.get(key)) for key in ('room1', 'room2')):
            return None
        temperatures.append(min(row['room1'], row['room2']))
        cursor = min(end, row['end'])
    return min(temperatures) if temperatures and cursor >= end - 1. else None


def room_trend(steps, start, end):
    """Mention a meaningful forecasted change during the described run."""
    if coldest_room(steps, start, end) is None:
        return ''
    temperatures = [min(row['room1'], row['room2']) for row in steps if start < row['end'] <= end + 1e-3]
    if len(temperatures) < 2 or abs(temperatures[-1] - temperatures[0]) < .25:
        return ''
    direction = 'drop' if temperatures[-1] < temperatures[0] else 'rise'
    return f' I expect the cooler room to {direction} to about {temperatures[-1]:.1f} °C.'


def mean_space_output(steps, start, end):
    energy = covered = 0.
    for row in steps:
        a, b = row['start'], row['end']
        seconds = min(end, b) - max(start, a)
        if seconds > 0. and finite_number(row.get('space_heat_kwh')):
            energy += row['space_heat_kwh'] * seconds / (b - a)
            covered += seconds
    return energy * 3600. / covered if covered > 0. and covered >= .95 * (end - start) else None


def cheaper_heating(steps, runs, phases, now, zone, room_min):
    """Identify a sustained reduction in heat as the electricity price rises."""
    shifts = [(early, later) for early, later in zip(runs, runs[1:]) if early[2] == 'heat' and later[2] == 'off']
    shifts += [(early, later) for early, later in zip(phases, phases[1:])
               if early[2] == 'high' and later[2] in ('half', 'gentle') and later[0] - early[1] <= 900.]
    for early, peak in sorted(shifts, key=lambda pair: pair[1][0]):
        if early[1] - early[0] < 1800. or peak[1] - peak[0] < 1800. or peak[0] > now + 24 * 3600.:
            continue
        early_window = max(early[0], early[1] - 7200.), early[1]
        peak_window = peak[0], min(peak[1], peak[0] + 7200.)
        before = window_price(steps, *early_window)
        during = window_price(steps, *peak_window)
        if not notably_different(before, during) or before >= during:
            continue
        if peak[2] != 'off':
            early_heat = mean_space_output(steps, *early_window)
            peak_heat = mean_space_output(steps, *peak_window)
            if not (finite_number(early_heat) and finite_number(peak_heat) and early_heat - peak_heat >= .25):
                continue
        low = coldest_room(steps, peak[0], peak[1])
        comfort = (finite_number(room_min) and finite_number(low) and low >= room_min)
        reserve = f' The cooler room should stay at or above {room_min:g} °C.' if comfort else ''
        resume = ''
        if peak[2] == 'off':
            later = next((r for r in runs if r[2] == 'heat' and r[0] >= peak[1] - 1. and r[1] - r[0] >= 600.), None)
            if later:
                next_price = window_price(steps, later[0], min(later[1], later[0] + 3600.))
                if notably_different(during, next_price) and during > next_price:
                    resume = f' I’ll pick up again {run_period(later, now, zone)} when power is cheaper.'
        ease = {'off': 'let the house coast', 'half': 'ease back to about half speed', 'gentle': 'ease off'}[peak[2]]
        window = run_period(peak, now, zone)
        return (
            f'I’m doing more of the heating while power is cheaper so I can {ease} during the pricier stretch {window}.{reserve}{resume}',
            f'I’m moving more of my heating into the cheaper stretch before prices rise {window}. That gives me room to {ease} when power costs more.{reserve}{resume}',
        )
    return None


def space_strategy(forecast, steps, runs, now, zone):
    """Explain the selected space-heating strategy using forecast evidence."""
    room_min = forecast.get('model', {}).get('room_min_c')
    planning = forecast.get('planning', {})
    first = runs[0]
    heat = next((r for r in runs if r[2] == 'heat' and r[1] - r[0] >= 600.), None)
    priced = forecast.get('currency') == 'SEK'
    balance = planning.get('heat_balance') or {}
    selected, coast = balance.get('selected') or {}, balance.get('coast') or {}
    selected_low, coast_low = selected.get('coldest_room_c'), coast.get('coldest_room_c')
    if (first[2] == 'heat' and (selected.get('first_command') or {}).get('action') == 'heat'
            and not balance.get('reference_before_coast_ventilation')
            and all(finite_number(value) for value in (selected_low, coast_low, room_min))
            and coast_low < room_min - .15 and selected_low - coast_low >= .3):
        current = window_price(steps, first[0], min(first[1], now + 3600.))
        later = window_price(steps, now + 3600., min(now + 10800., runs[-1][1]))
        pricier = priced and first[1] >= now + 2700. and notably_different(current, later) and current > later
        when = run_period(first, now, zone)
        lead = f'I’ll keep heating through the pricier stretch {when}.' if pricier else f'I’ll keep the heat going {when}.'
        caveat = ' The house may still run cooler than I’d like.' if selected_low < room_min - .15 else ''
        return 'tradeoff', (
            f'{lead} I tried waiting in the forecast, and that would have let the cooler room get too cold.{caveat}',
            f'If I waited, the forecast says the cooler room would drop below our usual minimum. {lead}{caveat}',
        )

    low = coldest_room(steps, now, runs[-1][1])
    if finite_number(low) and finite_number(room_min) and low < room_min - .15:
        if forecast.get('message') == 'Forecast heating capacity falls short of the room minimum':
            aim = 'The house needs more warmth than I expect to supply in this weather.'
        elif heat:
            when = run_period(heat, now, zone)
            aim = f'I’ll use the heating {when} to help the cooler room.'
        else:
            aim = f'The plan has little space heating scheduled {run_period(first, now, zone)}.'
        return 'comfort', (
            f'{aim} Keeping things comfy looks tight. The cooler room could dip to about {low:.1f} °C.',
            f'The cooler room may reach around {low:.1f} °C, below what we’re aiming for. {aim}',
        )

    context = forecast.get('journal_context') or {}
    phases = thermal_pace(steps, now, runs[-1][1], context.get('available_hz'))
    if priced:
        if shift := cheaper_heating(steps, runs, phases, now, zone, room_min):
            return 'shift', shift
        for pause, resume in zip(runs, runs[1:]):
            if not (pause[2] == 'off' and resume[2] == 'heat' and pause[1] - pause[0] >= 1800.
                    and resume[1] - resume[0] >= 600. and resume[0] - pause[1] < 1.
                    and resume[0] <= now + 24 * 3600.):
                continue
            resting = window_price(steps, pause[0], pause[1])
            heating = window_price(steps, resume[0], min(resume[1], resume[0] + 3600.))
            if notably_different(resting, heating) and resting > heating:
                window = run_period(pause, now, zone)
                restart = run_period(resume, now, zone)
                return 'coast', (
                    f'I’m letting the house coast through the pricier stretch {window}. I’ll get back to heating {restart} once power gets cheaper.',
                    f'I’ll skip the pricier stretch {window} and get back to heating when power is cheaper {restart}.',
                )

    phase = phases[0] if phases and phases[0][0] < now + 12 * 3600. else None
    if phase and phase[2] in ('half', 'gentle'):
        when = run_period(phase, now, zone)
        trend = room_trend(steps, phase[0], phase[1])
        if phase[2] == 'half':
            return 'steady', (
                f'I’ll keep the heating going at about half speed {when}.{trend}',
                f'I’m planning a steadier run at about half speed {when}.{trend}',
            )
        return 'steady', (
            f'I’ll settle into a gentler, steadier heating run {when}.{trend}',
            f'I’ll keep the heating ticking over {when}.{trend}',
        )
    if first[2] != 'heat':
        if heat:
            when = run_period(heat, now, zone)
            return 'rest', (
                f'I’ll start heating again {when}.',
                f'I’m planning to get back to heating {when}.',
            )
        when = run_period(first, now, zone)
        return 'rest', (
            f'I only expect a little space heating {when}.',
            f'Space heating is mostly on standby {when}.',
        )
    pause = next((r for r in runs[1:] if r[2] == 'off' and r[1] - r[0] >= 1800.), None)
    when = run_period(first, now, zone)
    if pause:
        later = run_period(pause, now, zone)
        break_note = f'I’ll start with some heat {when}, then take a break' if when == later else (
            f'I’ll heat {when}, then take a break {later}')
        return 'maintain', (
            f'I’ll heat the house first, then let it coast {later}.',
            f'{break_note}.',
        )
    if phase and phase[2] == 'high':
        when = run_period(phase, now, zone)
        trend = room_trend(steps, phase[0], phase[1])
        return 'maintain', (
            f'I’ll do some of the heating near full speed {when}.{trend}',
            f'I’m planning a stronger heating run {when}.{trend}',
        )
    trend = room_trend(steps, first[0], first[1])
    return 'maintain', (
        f'I’ll keep the heating going {when}.{trend}',
        f'I’m planning to run the heating {when}.{trend}',
    )


def plan_story(forecast, runs, zone, active, inline_allowed, previous=None, last_text=None):
    """Put the plan's space-heating strategy first in every version of the story."""
    now = forecast['generated_at']
    hello = greetings(now, zone, last_text)
    if forecast.get('space_heating_enabled') is False:
        note = 'Space heating is off. I’m looking after your hot water.' if active else 'Space heating is off.'
        return {'topics': {'greeting': hello, 'hot water': (note,)}, 'routes': [('greeting', 'hot water')]}
    if not runs:
        text = _WAITING.get(forecast.get('message'), 'I’m waiting on enough information to make a plan for the house.')
        return {'topics': {'greeting': hello, 'waiting': (text,)}, 'routes': [('greeting', 'waiting')]}

    steps = forecast.get('steps', ())
    context = forecast.get('journal_context') or {}
    focus, explanation = space_strategy(forecast, steps, runs, now, zone)
    topics = {'greeting': hello, focus: explanation}
    supporting = []
    outlook = ()
    prices = ()
    if forecast.get('currency') == 'SEK':
        prices = electricity_note(context)
        today, tomorrow = context.get('today_price'), context.get('tomorrow_price')
        if not forecast.get('tomorrow_unavailable') and notably_different(today, tomorrow):
            outlook = ('Tomorrow’s electricity looks cheaper overall.', 'The good news is that power looks cheaper tomorrow.') if tomorrow < today else (
                'Electricity looks more expensive overall tomorrow.', 'Tomorrow looks like a pricier day for power.')

    live = live_note(context) if active else ''
    if live and not (runs[0][2] == 'off' and context.get('compressor_hz') == 0.):
        supporting.insert(0, ('current', (live,)))

    if previous and previous[1] and focus in ('rest', 'maintain') and 0 < now - previous[0] <= 2700.:
        def next_heat(timeline):
            return next((r[0] for r in timeline if r[2] == 'heat' and r[0] >= now + 300. and r[1] - r[0] >= 900.), None)

        old, new = next_heat(previous[1]), next_heat(runs)
        if old is not None and new is not None and abs(old - new) >= 1800. and max(old, new) < min(previous[1][-1][1], runs[-1][1]):
            shift = 'earlier' if new < old else 'later'
            supporting.insert(0, ('change', (f'That puts the next stretch of heating a little {shift} than in my previous plan.',)))

    windows = (forecast.get('inline_plan') or {}).get('activity') or ()
    backup = next((w for w in windows if w.get('action') == 'heat' and finite_number(w.get('start'))
                   and now <= w['start'] < runs[-1][1]), None)
    if backup:
        when = period(backup['start'], now, zone)
        note = 'I can use a little backup heat if needed.' if inline_allowed else 'You’ve got the backup heater turned off, so I’ll leave it off.'
        supporting.insert(0, ('backup', (f'The forecast flags a stretch {when} where backup heat could help the house. {note}',)))

    if focus in ('comfort', 'maintain', 'steady', 'shift', 'coast'):
        weather = [(row['start'], row['outdoor']) for row in steps if finite_number(row.get('start'))
                   and now <= row['start'] < now + 18 * 3600 and finite_number(row.get('outdoor'))]
        if len(weather) >= 2:
            later_at, later = max(weather[1:], key=lambda row: abs(row[1] - weather[0][1]))
            change = later - weather[0][1]
            if abs(change) >= 4. and (focus == 'comfort') == (change < 0.):
                when = period(later_at, now, zone)
                note = f'Milder weather is expected {when}.' if change > 0 else f'It looks colder {when}.'
                supporting.append(('weather', (note,)))

    prefix = ('greeting',) if active else ('greeting', 'preview')
    if not active:
        topics['preview'] = ('Here’s what I’d do if Smart Control were active.',)
    opening = (*prefix, focus)
    if prices:
        topics['rate'] = prices
        opening = (*opening, 'rate')
    details = supporting[:2] + [('outlook', outlook)] if outlook else supporting[:3]
    topics.update(details)
    keys = [key for key, _ in details]
    routes = [(*opening, *keys)]
    if len(keys) >= 2:
        routes.append((*opening, *keys[1:]))
        routes.append((*opening, *keys[:-1]))
        if len(keys) > 2 and 'outlook' not in keys[:2]:
            routes.append((*opening, keys[1], keys[0], *keys[2:]))
    if last_text:
        topics = {key: tuple(text for text in variants if text not in last_text) or variants
                  for key, variants in topics.items()}
    return {'topics': topics, 'routes': list(dict.fromkeys(routes)), 'variation': int(now // 900)}


def built_in_story(story):
    route = story['routes'][0]
    variation = story.get('variation', 0)
    text = ' '.join(story['topics'][name][(variation + i) % len(story['topics'][name])]
                    for i, name in enumerate(route))
    return text, next(key for key in route if key not in _PREFIXES)


def narration_focus(reply, story):
    """Return the lead only when every clause matches the forecast facts."""
    if not isinstance(reply, str) or len(reply) > 2000:
        return None
    for route in story['routes']:
        pattern = ' '.join('(?:' + '|'.join(re.escape(s) for s in story['topics'][key]) + ')' for key in route)
        if re.fullmatch(pattern, reply):
            return next(key for key in route if key not in _PREFIXES)
    return None
