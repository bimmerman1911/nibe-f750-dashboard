"""Controller status and Recorder telemetry."""
from datetime import datetime, timezone
from homeassistant.components.sensor import SensorEntity
from .controller import DOMAIN
from .entity import ControllerEntity


async def async_setup_entry(hass, entry, async_add_entities):
    controller = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ControlSensor(controller, False), ControlSensor(controller, True), ForecastSensor(controller), ModelSensor(controller), CostSensor(controller)])


class ControlSensor(ControllerEntity, SensorEntity):
    def __init__(self, controller, telemetry):
        self.telemetry = telemetry
        super().__init__(controller, 'telemetry' if telemetry else 'status',
            'NIBE control telemetry' if telemetry else 'NIBE Smart Control status')

    @property
    def native_value(self):
        if self.telemetry:
            return datetime.fromtimestamp(self.controller.last_sample, timezone.utc).isoformat()
        return self.controller.status

    @property
    def extra_state_attributes(self):
        if self.telemetry:
            return {'readings': self.controller.telemetry}
        return {'targets': self.controller.targets, 'last_cycle': self.controller.data['last_cycle'],
                'last_attempt': self.controller.data['last_attempt']}


class ForecastSensor(ControllerEntity, SensorEntity):
    # Quarter-hour predictions already persist in the local accounting store.
    _unrecorded_attributes = frozenset({'forecast', 'plan_journal'})

    def __init__(self, controller):
        super().__init__(controller, 'forecast', 'NIBE heating forecast')

    @property
    def native_value(self):
        return self.controller.forecast.get('status','Waiting for forecast')

    @property
    def extra_state_attributes(self):
        return {'controller_domain': DOMAIN, 'forecast': self.controller.forecast,
                'plan_id': self.controller.forecast.get('plan_id'),
                'plan_journal': self.controller.journal.entries if self.controller.journal else [],
                'record_count':len(self.controller.prediction_log)}


class ModelSensor(ControllerEntity, SensorEntity):
    def __init__(self, controller):
        super().__init__(controller, 'model', 'NIBE adaptive model')

    @property
    def native_value(self):
        return self.controller.learner.diagnostics()['state']

    @property
    def extra_state_attributes(self):
        return {'controller_domain': DOMAIN, **self.controller.learning_diagnostics()}


class CostSensor(ControllerEntity, SensorEntity):
    # The rolling chart is already persisted in our local accounting store.
    # Avoid duplicating its large changing payload in Recorder on every update.
    _unrecorded_attributes = frozenset({'electricity'})

    def __init__(self, controller):
        super().__init__(controller, 'electricity_history', 'NIBE electricity history')

    @property
    def native_value(self):
        return 'Recording' if self.controller.costs else 'Starting'

    @property
    def extra_state_attributes(self):
        controller = self.controller
        active = (controller.data['enabled'] and controller.status == 'Running'
                  and controller.control.get('mode') == 'Adaptive')
        daily = controller.accounting.daily_cost(controller.clock(), controller.forecast,
                                                 active, controller.inline_heat_allowed)
        return {'controller_domain': DOMAIN, 'electricity': {**controller.costs, 'daily': daily}}
