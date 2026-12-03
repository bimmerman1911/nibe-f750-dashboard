"""Compare modeled electricity costs at equal end-of-plan heat reserves."""
REFERENCE_ROOM_C = 20.


def cost_basis(plan):
    """Keep enough information for the comparison without saving a second plan."""
    terminal = plan.get('terminal_state')
    if not terminal or not plan['steps']:
        return None
    model = plan['model']
    planning = plan['planning']
    capacity = model['thermal_capacity_kwh_per_k']
    room_deficit = room_excess = tank_deficit = 0.
    for row in plan['steps']:
        hours = (row['end'] - row['start']) / 3600.
        room_deficit += hours * max(0., model['room_min_c'] - min(row['room1'], row['room2']))
        room_excess += hours * max(0., max(row['room1'], row['room2']) - model['room_max_c'])
        tank_deficit += hours * max(0., model['tank_min_c'] - row['water'])
    return {
        'start': plan['steps'][0]['start'],
        'end': plan['horizon_end'],
        'electricity_cost': plan['model_cost'],
        'room_reserve_kwh': min(REFERENCE_ROOM_C * capacity,
                                terminal['room_c'] * capacity + terminal['in_transit_kwh']),
        'tank_reserve_kwh': min(terminal['tank_c'], model['tank_max_c']) * model['tank_capacity_kwh_per_k'],
        'room_heat_price': planning['terminal_heat_value_sek_per_kwh'],
        'water_heat_price': planning['terminal_water_heat_value_sek_per_kwh'],
        'room_deficit_c_hours': room_deficit,
        'room_excess_c_hours': room_excess,
        'tank_deficit_c_hours': tank_deficit,
        'morning_shortfall_c': plan['morning_shortfall'],
    }


def compare_plan_costs(optimized, thermostat, inline_allowed):
    """Price both runs and bring each to the higher of their two reserves."""
    if not optimized or not thermostat:
        return None
    if any(abs(optimized[key] - thermostat[key]) > .001 for key in ('start', 'end')):
        return None
    room_reserve = max(optimized['room_reserve_kwh'], thermostat['room_reserve_kwh'])
    tank_reserve = max(optimized['tank_reserve_kwh'], thermostat['tank_reserve_kwh'])

    def adjusted(basis):
        room_top_up = (room_reserve - basis['room_reserve_kwh']) * thermostat['room_heat_price']
        tank_top_up = (tank_reserve - basis['tank_reserve_kwh']) * thermostat['water_heat_price']
        return basis['electricity_cost'] + room_top_up + tank_top_up

    smart_cost, reference_cost = adjusted(optimized), adjusted(thermostat)
    # A lower bill alone is misleading when one run leaves the house or
    # hot water outside its configured limits for materially longer.
    comparable_comfort = all(abs(optimized[key] - thermostat[key]) <= tolerance for key, tolerance in (
        ('room_deficit_c_hours', .25), ('room_excess_c_hours', .25),
        ('tank_deficit_c_hours', .75), ('morning_shortfall_c', .5),
    ))
    return {
        'start': optimized['start'],
        'end': optimized['end'],
        'optimized_cost_sek': smart_cost,
        'thermostat_cost_sek': reference_cost,
        'optimized_electricity_sek': optimized['electricity_cost'],
        'thermostat_electricity_sek': thermostat['electricity_cost'],
        'savings_sek': reference_cost - smart_cost if comparable_comfort else None,
        'comparable_comfort': comparable_comfort,
        'inline_allowed': inline_allowed,
    }
