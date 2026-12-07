"""Summarise the existing plan as a note from the heat pump."""

from datetime import datetime
from math import isfinite
import re

_ACTIONS = {'heat': 'heat the house', 'off': 'let the compressor rest', 'dhw': 'warm up the hot water'}
_WAITING = {
    'Fresh room and tank readings are needed for predictions': 'I’m waiting for fresh room and tank temperatures before I can plan ahead.',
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
    """Use native activity times, including changes inside a price slot."""
    runs = []
    timestamp = forecast['generated_at']
    for row in forecast.get('steps', ()):
        for event in row.get('activity') or (row,):
            start, end, action = (event.get(k) for k in ('start', 'end', 'action'))
            if not (finite_number(start) and finite_number(end) and action in _ACTIONS):
                continue
            start = max(start, timestamp)
            if end <= start:
                continue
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


def live_note(context):
    hz, limit = context.get('compressor_hz'), context.get('available_hz')
    if context.get('defrosting'):
        return 'I’m clearing frost just now.', False
    if not finite_number(hz) or hz < 0:
        return '', False
    if hz == 0:
        return 'I’m giving the compressor a rest right now.', False
    if context.get('priority') == 'Hot water':
        return 'I’m looking after the hot water right now.', False
    if finite_number(limit) and limit > 0:
        if hz >= .95 * limit:
            return 'I’m running at full speed right now.', True
        if hz >= .85 * limit:
            return 'I’m running near full speed right now.', True
        if .4 <= hz / limit <= .62:
            return 'I’m running at about half speed right now.', False
    return ('I’m heating the house right now.' if context.get('priority') == 'Heating' else ''), False


def plan_story(forecast, runs, zone, active, inline_allowed, previous=None, last_focus=None, last_text=None):
    """Offer different ways to tell the same verified facts in everyday language."""
    now = forecast['generated_at']
    hello = greetings(now, zone, last_text)
    if not runs:
        text = _WAITING.get(forecast.get('message'), 'I’m waiting on enough information to make a plan for the house.')
        return {'topics': {'greeting': hello, 'waiting': (text,)}, 'routes': [('greeting', 'waiting')]}

    steps = forecast.get('steps', ())
    context = forecast.get('journal_context') or {}
    limit = runs[-1][1]
    first = runs[0]
    live, running_hard = live_note(context) if active else ('', False)
    topics = {}

    def when(timestamp, soon='later on'):
        return soon if timestamp < now + 1800 else period(timestamp, now, zone)

    room_min = forecast.get('model', {}).get('room_min_c')
    samples = [(row['end'], min(row['room1'], row['room2'])) for row in steps
               if all(finite_number(row.get(key)) for key in ('end', 'room1', 'room2'))]
    if samples and finite_number(room_min):
        low_at, low = min(samples, key=lambda pair: pair[1])
        if low < room_min - .15:
            window = when(low_at, 'soon')
            topics['comfort'] = (100, (
                f'Keeping the house comfy looks tricky {window}. The cooler room could dip to about {low:.1f} °C, below what we’re aiming for.',
                f'The cooler room may feel a little chilly {window}, at around {low:.1f} °C. That’s below our usual minimum.',
            ))

    shortfall = forecast.get('dhw_deadline_shortfall_c')
    if finite_number(shortfall) and shortfall >= .5:
        topics['reserve'] = (100, (
            'Getting the hot water fully topped up by early morning looks tight. I may fall short of our usual reserve.',
            'I’m making room for the hot-water top-up, though the tank may still be short of full in the early morning.',
        ))

    balance = forecast.get('planning', {}).get('heat_balance') or {}
    selected, coast = balance.get('selected') or {}, balance.get('coast') or {}
    selected_low, coast_low = selected.get('coldest_room_c'), coast.get('coldest_room_c')
    if (first[2] == 'heat' and (selected.get('first_command') or {}).get('action') == 'heat'
            and not balance.get('reference_before_coast_ventilation')
            and all(finite_number(value) for value in (selected_low, coast_low, room_min))
            and coast_low < room_min - .15 and selected_low - coast_low >= .3):
        topics['tradeoff'] = (93, (
            'I’ll keep some heat going for now. I looked at waiting, and that would have let the cooler room get too chilly.',
            'I’m keeping the house warm through this stretch. If I waited to get going, the cooler room would drop below our usual minimum.',
        ))

    phases = thermal_pace(steps, now, limit, context.get('available_hz'))
    for a, b in zip(phases, phases[1:]):
        speeds = {a[2], b[2]}
        if len(speeds) != 2 or 'high' not in speeds or b[0] - a[1] > 900 or b[0] > now + 18 * 3600:
            continue
        window = when(b[0], 'before long')
        before, after = _PACE[a[2]], _PACE[b[2]]
        a_price = window_price(steps, a[0], a[1])
        b_price = window_price(steps, b[0], b[1])
        price = ''
        if notably_different(a_price, b_price):
            price = ' as electricity gets pricier' if b_price > a_price else ' when electricity looks cheaper'
        if a[0] <= now + 1800 and a[2] == 'high' and running_hard:
            ease = 'ease back to about half speed' if b[2] == 'half' else 'ease off'
            words = (f'I’ll keep the heat up for a while, then {ease} {window}{price}.',
                     f'I’m aiming to {ease} {window}{price}. I’ll keep the heating going until then.')
        else:
            beginning = when(a[0], 'for a while')
            words = (f'My plan is to {before} {beginning}, then {after} {window}{price}.',
                     f'I’ll {after} {window}{price}. Ahead of that, I’m planning to {before}.')
        topics['pace'] = (89, words)
        break
    if 'pace' not in topics and phases:
        start, _, pace = max(phases, key=lambda phase: phase[1] - phase[0])
        window = when(start, 'for a while')
        topics['pace'] = (75, (
            f'I’m planning to {_PACE[pace]} {window} while I heat the house.',
            f'For the house, I expect to {_PACE[pace]} {window}.',
        ))

    if forecast.get('currency') == 'SEK':
        for pause, resume in zip(runs, runs[1:]):
            if not (pause[2] == 'off' and pause[1] - pause[0] >= 1800 and resume[0] <= now + 24 * 3600
                    and abs(resume[0] - pause[1]) < 1 and resume[1] - resume[0] >= 600):
                continue
            rest_price = window_price(steps, pause[0], pause[1])
            run_price = window_price(steps, resume[0], min(resume[1], resume[0] + 3600))
            if not notably_different(rest_price, run_price):
                continue
            window = when(pause[0], 'for a while')
            if rest_price > run_price:
                words = (f'I’ll sit out the pricier stretch {window} and {_ACTIONS[resume[2]]} once power gets cheaper.',
                         f'I can take a break {window}. I’ll get back to work after the price comes down.')
            else:
                words = (f'I’ll take a break {window}, then {_ACTIONS[resume[2]]}, even though power is expected to cost more by then.',
                         f'I’ve planned a rest {window}. The next time I {_ACTIONS[resume[2]]}, electricity looks pricier.')
            topics['prices'] = (86, words)
            break

        rate = context.get('current_price')
        today = context.get('today_price')
        tomorrow = context.get('tomorrow_price')
        if finite_number(rate):
            rounded = f'{round(rate, 1) or 0.:g}'
            topics['rate'] = (68, (f'Electricity’s around {rounded} kr/kWh.', f'Power is going for about {rounded} kr/kWh.'))
        if not forecast.get('tomorrow_unavailable') and notably_different(today, tomorrow):
            if tomorrow < today:
                words = ('Tomorrow’s prices look better overall.', 'The good news is that electricity looks cheaper overall tomorrow.')
            else:
                words = ('Electricity looks more expensive overall tomorrow.', 'Tomorrow looks like a pricier day for power.')
            topics['outlook'] = (79, words)

    if previous and 0 < now - previous[0] <= 2700 and previous[1]:
        older = previous[1]
        for action in ('heat', 'dhw'):
            old = next((r for r in older if r[2] == action and r[0] >= now + 300 and r[1] - r[0] >= 900), None)
            new = next((r for r in runs if r[2] == action and r[0] >= now + 300 and r[1] - r[0] >= 900), None)
            if old and new and max(old[0], new[0]) < min(older[-1][1], limit) and abs(old[0] - new[0]) >= 1800:
                shift = 'earlier' if new[0] < old[0] else 'later'
                window = when(new[0], 'before long')
                topics['change'] = (88, (
                    f'I’ve moved the next time I’ll {_ACTIONS[action]} a little {shift}. I’m aiming for {window}.',
                    f'I’ve had a change of plan. I’ll {_ACTIONS[action]} {shift} than I thought, {window}.',
                ))
                break

    charging = next((r for r in runs if r[2] == 'dhw' and r[1] - r[0] >= 900), None)
    if charging:
        start, end, _ = charging
        window = when(start, 'shortly')
        follows = any(r[2] == 'heat' and end <= r[0] <= end + 1800 for r in runs)
        after = ' Then I’ll get back to heating the house.' if follows else ''
        topics['water'] = (84 if start < now + 3600 else 62, (
            f'I’ve set aside some time for hot water {window}.{after}',
            f'I’ll give the hot water a turn {window}.{after}',
        ))

    windows = (forecast.get('inline_plan') or {}).get('windows') or ()
    candidate = next((w for w in windows if finite_number(w.get('start')) and now - 60 <= w['start'] <= limit), None)
    if candidate:
        window = when(candidate['start'], 'soon')
        permission = 'I’ll only bring it in if the plan calls for it.' if inline_allowed else 'You’ve got the backup heater turned off, so I’ll leave it off.'
        topics['backup'] = (92 if candidate['start'] < now + 3600 else 63, (
            f'A little backup heat could help {window}. {permission}',
            f'I could use a hand from the backup heater {window}. {permission}',
        ))

    if live:
        cold = finite_number(context.get('outside_c')) and context['outside_c'] <= 4.
        variants = (f'It’s chilly outside, and {live}', live) if cold else (live,)
        topics['current'] = (80 if cold else 72, variants)

    outdoor = [(row['start'], row['outdoor']) for row in steps if finite_number(row.get('start'))
               and now <= row['start'] <= now + 18 * 3600 and finite_number(row.get('outdoor'))]
    if len(outdoor) >= 2:
        start_temp = outdoor[0][1]
        strongest_change = max(outdoor[1:], key=lambda sample: abs(sample[1] - start_temp))
        when_outside, later_temp = strongest_change
        if abs(later_temp - start_temp) >= 4.:
            change = 'milder' if later_temp > start_temp else 'colder'
            window = when(when_outside)
            topics['weather'] = (66, (
                f'It looks like it’ll feel {change} outside {window}.',
                f'I’m expecting {change} weather {window}.',
            ))

    if not {'tradeoff', 'pace', 'prices', 'water', 'change'} & topics.keys():
        window = when(first[0], 'for now')
        later = next((r for r in runs[1:] if r[1] - r[0] >= 1800), None)
        follow = f' After that I’ll {_ACTIONS[later[2]]} {when(later[0], "later on")}.' if later else ''
        topics['schedule'] = (71, (f'I plan to {_ACTIONS[first[2]]} {window}.{follow}',
                                   f'For the next stretch, I’ll {_ACTIONS[first[2]]}.{follow}'))

    # Let the strongest evidence lead, with a different angle on similar plans.
    conflicts = [{'comfort', 'tradeoff'}, {'pace', 'schedule'}, {'pace', 'prices'},
                 {'prices', 'water'}, {'change', 'water'}]
    if context.get('priority') == 'Hot water':
        conflicts.append({'current', 'water'})
    if first[2] == 'off' and context.get('compressor_hz') == 0.:
        conflicts.extend(({'current', 'prices'}, {'current', 'schedule'}))
    def score(key):
        weight = topics[key][0]
        return weight - (9 if key == last_focus and weight < 90 else 0)

    ranked = sorted(topics, key=score, reverse=True)[:6]
    strongest = ranked[0]
    leads = [key for key in ranked if key != 'outlook' and score(strongest) - score(key) <= 10][:3]
    if not leads:
        leads = [next(key for key in ranked if key != 'outlook')]
    routes = []
    prefix = ('greeting',) if active else ('greeting', 'preview')

    def story_order(lead, *detail):
        ending = ('outlook',) if 'outlook' in detail else ()
        return (*prefix, lead, *(key for key in detail if key != 'outlook'), *ending)

    for lead in leads:
        supporting = []
        for key in ranked:
            if key != lead and all({key, other} not in conflicts for other in (lead, *supporting)):
                supporting.append(key)
        if supporting:
            details = [key for key in supporting if key != 'outlook']
            ending = ['outlook'] if 'outlook' in supporting[:3] else []
            routes.append(story_order(lead, *details[:3 - len(ending)], *ending))
            routes.append(story_order(lead, *supporting[:2]))
            if len(details) >= 2:
                routes.append(story_order(lead, details[1], details[0], *ending))
        else:
            routes.append((*prefix, lead))
    choices = {key: topics[key][1] for route in routes for key in route if key not in _PREFIXES}
    if last_text:
        choices = {key: tuple(text for text in variants if text not in last_text) or variants
                   for key, variants in choices.items()}
    choices['greeting'] = hello
    if not active:
        choices['preview'] = ('Here’s what I’d do if Smart Control were active.',)
    return {'topics': choices, 'routes': list(dict.fromkeys(routes)), 'variation': int(now // 900)}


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
