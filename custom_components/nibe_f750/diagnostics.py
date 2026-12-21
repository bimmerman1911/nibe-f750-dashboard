"""Local model diagnostics, downloadable through HA's integration UI."""
from .controller import DOMAIN
from .pump_validation import summary


async def async_get_config_entry_diagnostics(hass, entry):
    controller = hass.data[DOMAIN][entry.entry_id]
    return {'status':controller.status, 'control':controller.control,
            'plan_id':controller.forecast.get('plan_id'),
            'decision_replays':controller.replays.export(controller.prediction_log),
            'heating_resume_pending': controller.data['heating_resume'],
            'learning':controller.learning_diagnostics(),
            'building_history':controller.building.dump(),
            'defrost_prediction': controller.building.frost.diagnostics(),
            'local_weather':controller.forecast.get('local_weather', {}),
            'ventilation':controller.control.get('ventilation'),
            'ventilation_history':controller.ventilation.dump(),
            'offset_response':controller.offset_learner.dump(),
            'pump_response_validation':summary(controller.prediction_log),
            'indoor_forecast_validation':controller.room_checks.summary(
                controller.clock(), controller.building.heat_balance.parameters()),
            'indoor_forecast_all_models':controller.room_checks.summary(controller.clock()),
            'indoor_forecast_checks':controller.room_checks.records,
            'calibrated_response':controller.forecast.get('offset_response', {}),
            'targets':controller.targets, 'write_timestamps':{
                k:controller.data[k] for k in ('last_cycle','last_attempt')},
            'planning':controller.forecast.get('planning',{}),
            'emitter_calibration':controller.forecast.get('emitter',{}),
            'command_preview':controller.forecast.get('commands',[])[:8],
            'forecast_steps':controller.forecast.get('steps',[]),
            'forecast_commands':controller.forecast.get('commands',[]),
            'morning_completed_date':controller.data.get('dhw_morning_completed_date'),
            'forecast_model':controller.forecast.get('model',{}),
            'inline_plan':controller.forecast.get('inline_plan'),
            'daily_default_cost':controller.forecast.get('daily_default_cost'),
            'daily_cost_comparison':controller.daily_cost(),
            'degree_minute_recovery':controller.degree_recovery.event,
            'forecast_summary':{k:controller.forecast.get(k) for k in
                ('status','message','generated_at','horizon_end','initial_room','initial_water','model_cost','inline_kwh','recovery_plan','constraint_violation_score','dhw_deadline_shortfall_c','planner','dhw_auxiliary_uncertain')},
            'model_state':controller.learner.dump(),
            'recent_decisions':controller.decision_log[-32:],
            'current_inputs':controller.telemetry}
