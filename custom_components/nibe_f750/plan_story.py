"""Turn an existing schedule and its diagnostics into candidate journal stories."""

from datetime import datetime
from math import isfinite
import re

_ACTIONS = {'heat': 'heat the house', 'off': 'give the compressor a break', 'dhw': 'warm up the hot water'}
_WAITING = {
    'Fresh room and tank readings are needed for predictions': 'I’m waiting for fresh room and tank temperatures before I can plan ahead.',
    'Fresh reported compressor frequency limit is needed': 'I’m waiting to hear how much compressor speed is available before I plan ahead.',
    'No continuous known-price and weather interval is available': 'I’m waiting for a stretch with both electricity prices and a weather forecast.',
    'Hourly weather entity unavailable': 'I’m waiting for the hourly weather forecast before I can plan ahead.',
    'Timestamped Nord Pool prices unavailable or multiple price integrations found': 'I don’t have a usable set of upcoming electricity prices yet.',
}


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


def local_time(timestamp, reference, zone):
    local = datetime.fromtimestamp(timestamp, zone)
    day = datetime.fromtimestamp(reference, zone).date()
    text = local.strftime('%H:%M' if local.date() == day else '%a %H:%M')
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        text += local.strftime(' %Z')
    return text


def window_price(steps, start, end):
    weighted = covered = 0.
    for row in steps:
        a, b, price = (row.get(k) for k in ('start', 'end', 'price'))
        if all(finite_number(value) for value in (a, b, price)):
            seconds = max(0., min(end, b) - max(start, a))
            weighted += price * seconds
            covered += seconds
    return weighted / covered if covered > 0 and covered >= (end - start) * .95 else None


def temperature_samples(steps):
    return [(row['end'], min(row['room1'], row['room2'])) for row in steps
            if all(finite_number(row.get(key)) for key in ('end', 'room1', 'room2'))]


def plan_story(forecast, runs, zone, active, inline_allowed, previous=None, last_focus=None):
    """Build self-contained highlights. Each allowed reading describes actual plan evidence."""
    now = forecast['generated_at']
    if not runs:
        text = _WAITING.get(forecast.get('message'), 'I’m waiting on enough information to make a heating plan.')
        return {'topics': {'waiting': (text,)}, 'routes': [('waiting',)]}

    def clock(point):
        return local_time(point, now, zone)

    def window(run):
        start, end, _ = run
        return f'until {clock(end)}' if start <= now + 60 else f'from {clock(start)} to {clock(end)}'

    steps = forecast.get('steps', ())
    limit = now + 12 * 3600
    first = runs[0]
    samples = [(time, temp) for time, temp in temperature_samples(steps) if now < time <= limit]
    topics = {}
    room_min = forecast.get('model', {}).get('room_min_c')
    if samples and finite_number(room_min):
        low_at, low = min(samples, key=lambda pair: pair[1])
        if low < room_min - .15:
            topics['comfort'] = (100, (
                f'The cooler room could dip to about {low:.1f} °C around {clock(low_at)}. '
                f'That’s below our {room_min:g} °C minimum. I’ll {_ACTIONS[first[2]]} {window(first)}.',
                f'Keeping the house at {room_min:g} °C looks tough in this plan. '
                f'I expect the cooler room to reach about {low:.1f} °C around {clock(low_at)}.',
            ))

    shortfall = forecast.get('dhw_deadline_shortfall_c')
    if finite_number(shortfall) and shortfall >= .5:
        topics['reserve'] = (100, (
            f'I may come up about {shortfall:.1f} °C short of the hot-water goal at 06:00.',
            f'The 06:00 hot-water top-up looks tight. I’m expecting to miss the target by about {shortfall:.1f} °C.',
        ))

    balance = forecast.get('planning', {}).get('heat_balance') or {}
    actual, coast = balance.get('selected') or {}, balance.get('coast') or {}
    selected_low, coast_low = actual.get('coldest_room_c'), coast.get('coldest_room_c')
    selected_command = actual.get('first_command') or {}
    if (first[2] == 'heat' and selected_command.get('action') == 'heat'
            and not balance.get('reference_before_coast_ventilation')
            and all(finite_number(value) for value in (selected_low, coast_low, room_min))
            and coast_low < room_min - .15 and selected_low - coast_low >= .3):
        topics['tradeoff'] = (94, (
            f'I’ll heat the house {window(first)}. In the forecast where I waited, the cooler room dipped to about '
            f'{coast_low:.1f} °C. With this plan I’m expecting about {selected_low:.1f} °C at its coldest.',
            f'Waiting to heat looked too chilly. The forecast put the cooler room at {coast_low:.1f} °C if I waited, '
            f'and about {selected_low:.1f} °C with the heating I’ve planned.',
        ))

    if forecast.get('currency') == 'SEK':
        for pause, resume in zip(runs, runs[1:]):
            if not (pause[2] == 'off' and pause[1] - pause[0] >= 1800 and resume[0] <= limit
                    and abs(resume[0] - pause[1]) < 1 and resume[1] - resume[0] >= 600):
                continue
            rest_price = window_price(steps, pause[0], pause[1])
            run_price = window_price(steps, resume[0], min(resume[1], resume[0] + 3600))
            if rest_price is None or run_price is None or abs(rest_price - run_price) < max(.25, .18 * max(abs(rest_price), abs(run_price))):
                continue
            price_change = f'about {rest_price:.2f} SEK/kWh during the break and {run_price:.2f} as I get going again'
            end_room = next(((time, temp) for time, temp in reversed(samples)
                             if pause[0] < time <= pause[1] and pause[1] - time <= 900), None)
            room_note = ''
            if end_room and 'comfort' not in topics:
                time, temp = end_room
                room_note = f' I expect the cooler room to be around {temp:.1f} °C at {clock(time)}.'
            if rest_price > run_price:
                opening = f'I’ll sit out the pricier stretch {window(pause)}, then {_ACTIONS[resume[2]]}.'
                alternate = (f'I expect to {_ACTIONS[resume[2]]} at {clock(resume[0])}, after a break when electricity averages '
                             f'{rest_price:.2f} SEK/kWh. It looks closer to {run_price:.2f} SEK/kWh when I get going.')
            else:
                opening = f'I’m planning a break {window(pause)}, then I’ll {_ACTIONS[resume[2]]} when power costs more.'
                alternate = (f'Power is around {rest_price:.2f} SEK/kWh during my break. '
                             f'I expect to {_ACTIONS[resume[2]]} at {clock(resume[0])}, closer to {run_price:.2f} SEK/kWh.')
            topics['prices'] = (86, (
                f'{opening} The forecast puts power at {price_change}.{room_note}',
                f'{alternate}{room_note}',
            ))
            break

    if previous and 0 < now - previous[0] <= 2700 and previous[1]:
        older = previous[1]
        for action in ('heat', 'dhw'):
            old = next((r for r in older if r[2] == action and r[0] >= now + 300 and r[1] - r[0] >= 900), None)
            new = next((r for r in runs if r[2] == action and r[0] >= now + 300 and r[1] - r[0] >= 900), None)
            if old and new and max(old[0], new[0]) < min(older[-1][1], runs[-1][1], limit) and abs(old[0] - new[0]) >= 1800:
                topics['change'] = (88, (
                    f'I had planned to {_ACTIONS[action]} at {clock(old[0])}. I now expect to start at {clock(new[0])}.',
                    f'A change from the last plan. I now expect to {_ACTIONS[action]} starting at {clock(new[0])}. '
                    f'Before, I had that pencilled in for {clock(old[0])}.',
                ))
                break

    charging = next((r for r in runs if r[2] == 'dhw' and r[0] < limit and r[1] - r[0] >= 900), None)
    if charging:
        start, end, _ = charging
        next_heat = next((r for r in runs if r[2] == 'heat' and r[0] >= end and r[0] <= end + 1800), None)
        continue_heating = ''
        if next_heat:
            restart = f' at {clock(next_heat[0])}' if next_heat[0] > end + 60 else ''
            continue_heating = f' After that I expect to turn back to the house{restart}.'
        topics['water'] = (82 if start < now + 3600 else 61, (
            f'Hot water gets its own {round((end - start) / 60)}-minute turn {window(charging)}.{continue_heating}',
            f'I’m setting aside {round((end - start) / 60)} minutes for hot water, '
            f'{window(charging)}.{continue_heating}',
        ))

    windows = (forecast.get('inline_plan') or {}).get('windows') or ()
    candidate = next((w for w in windows if finite_number(w.get('start')) and now - 60 <= w['start'] <= limit), None)
    if candidate:
        start = clock(candidate['start'])
        energy = candidate.get('estimated_kwh')
        estimate = f'about {energy:.1f} kWh of backup heat' if finite_number(energy) and energy >= .05 else 'some backup heat'
        permission = 'I’d only bring it in during that planned window.' if inline_allowed else 'You’ve got the backup heater turned off, so I’ll leave it off.'
        topics['backup'] = (92 if candidate['start'] < now + 3600 else 62, (
            f'I’ve found a spot for {estimate} starting at {start}. {permission}',
            f'The forecast suggests {estimate} could help at {start}. {permission}',
        ))

    heat = next((r for r in runs if r[2] == 'heat' and r[0] < limit and r[1] - r[0] >= 2700), None)
    if heat:
        heating_rows = [r for r in steps if finite_number(r.get('start')) and finite_number(r.get('end'))
                        and heat[0] <= r['start'] < r['end'] <= heat[1]
                        and finite_number(r.get('space_heating_minutes')) and finite_number(r.get('space_high_minutes'))]
        heating = sum(r['space_heating_minutes'] for r in heating_rows)
        gentle = heating - sum(r['space_high_minutes'] for r in heating_rows)
        detail = f'For about {round(gentle)} minutes of that stretch I expect to run at a gentler pace.' if gentle >= 30 and gentle >= heating * .70 else ''
        end_sample = next(((time, temp) for time, temp in reversed(samples) if heat[0] < time <= heat[1]), None)
        if not detail and end_sample:
            time, temp = end_sample
            detail = f'I expect the cooler room to be around {temp:.1f} °C at {clock(time)}.'
        if detail:
            topics['heating'] = (73 if gentle >= 30 else 67, (
                f'I’ve set aside a stretch to heat the house {window(heat)}. {detail}',
                f'The heating is set to run {window(heat)}. {detail}',
            ))

    outdoor = [(r['start'], r['outdoor']) for r in steps if finite_number(r.get('start'))
               and now <= r['start'] <= now + 6 * 3600 and finite_number(r.get('outdoor'))]
    if topics and outdoor and abs(outdoor[-1][1] - outdoor[0][1]) >= 3:
        time, finish = outdoor[-1]
        begin = outdoor[0][1]
        direction = 'warmer' if finish > begin else 'colder'
        topics['weather'] = (59, (
            f'It looks like it’ll get {direction} outside, from about {begin:.1f} °C to {finish:.1f} °C by {clock(time)}.',
            f'The outdoor forecast changes by about {abs(finish - begin):.1f} °C by {clock(time)}, '
            f'with {direction} air on the way.',
        ))

    if not topics:
        next_run = next((r for r in runs[1:] if r[0] <= limit and r[1] - r[0] >= 600), None)
        follow = f' Then I expect to {_ACTIONS[next_run[2]]} {window(next_run)}.' if next_run else ''
        topics['schedule'] = (0, (f'I’ll {_ACTIONS[first[2]]} {window(first)}.{follow}',
                                   f'My next stretch is to {_ACTIONS[first[2]]} {window(first)}.{follow}'))

    # Keep urgent evidence at the front. For similarly useful angles, give Liquid
    # a choice of lead and let it drop any detail that doesn't add to its story.
    def lead_score(key):
        priority = topics[key][0]
        return priority - (7 if key == last_focus and priority < 90 else 0)

    ranked = sorted(topics, key=lead_score, reverse=True)[:4]
    lead = next(key for key in ranked if key != 'weather')
    leads = [key for key in ranked if key != 'weather' and lead_score(lead) - lead_score(key) <= 6][:2]
    if lead != last_focus and last_focus in leads and topics[last_focus][0] < 90:
        leads.remove(last_focus)
    routes = []
    for key in leads:
        supporting = [other for other in ranked if other != key and {key, other} not in (
            {'comfort', 'tradeoff'}, {'comfort', 'heating'}, {'heating', 'tradeoff'}, {'change', 'water'})]
        routes.extend((key, other) for other in supporting[:2])
        routes.append((key,))
    if not active:
        topics['preview'] = (0, ('Here’s what I’d do if Smart Control were active.',))
        routes = [('preview', *route) for route in routes]
    return {'topics': {key: topics[key][1] for route in routes for key in route}, 'routes': routes}


def built_in_story(story):
    route = story['routes'][0]
    return ' '.join(story['topics'][name][0] for name in route), next(key for key in route if key != 'preview')


def narration_focus(reply, story):
    """Return the accepted lead, using only the sentence blocks approved for this forecast."""
    if not isinstance(reply, str) or len(reply) > 2000:
        return None
    for route in story['routes']:
        pattern = ' '.join('(?:' + '|'.join(re.escape(s) for s in story['topics'][key]) + ')' for key in route)
        if re.fullmatch(pattern, reply):
            return next(key for key in route if key != 'preview')
    return None
