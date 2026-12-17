"""Switches for Smart Control, inline heater permission and space heating."""
from homeassistant.components.switch import SwitchEntity
from .controller import DOMAIN
from .entity import ControllerEntity


async def async_setup_entry(hass, entry, async_add_entities):
    controller = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ControlSwitch(controller), InlineHeatSwitch(controller), SpaceHeatingSwitch(controller)])


class ControlSwitch(ControllerEntity, SwitchEntity):
    def __init__(self, controller):
        super().__init__(controller, 'enabled', 'NIBE Smart Control')

    @property
    def is_on(self):
        return self.controller.data['enabled']

    @property
    def extra_state_attributes(self):
        return {'controller_domain': DOMAIN, 'status': self.controller.status, 'targets': self.controller.targets,'control': self.controller.control,
                'learning':self.controller.learner.diagnostics(),
                'last_cycle': self.controller.data['last_cycle'],
                'last_attempt': self.controller.data['last_attempt']}

    async def async_turn_on(self, **kwargs):
        await self.controller.async_enable(True)

    async def async_turn_off(self, **kwargs):
        await self.controller.async_enable(False)


class InlineHeatSwitch(ControllerEntity, SwitchEntity):
    _attr_icon = 'mdi:radiator'

    def __init__(self, controller):
        super().__init__(controller, 'inline_requests', 'NIBE Inline Heater')

    @property
    def is_on(self):
        return self.controller.data['inline_heat_allowed']

    @property
    def extra_state_attributes(self):
        return {'nibe_inline_requests': True, 'cap': self.controller.control.get('inline_heat')}

    async def async_turn_on(self, **kwargs):
        await self.controller.async_enable_inline_heat(True)

    async def async_turn_off(self, **kwargs):
        await self.controller.async_enable_inline_heat(False)


class SpaceHeatingSwitch(ControllerEntity, SwitchEntity):
    _attr_icon = 'mdi:home-thermometer-outline'

    def __init__(self, controller):
        super().__init__(controller, 'space_heating', 'NIBE Space Heating')

    @property
    def is_on(self):
        return self.controller.data['space_heating_enabled']

    @property
    def extra_state_attributes(self):
        return {'nibe_space_heating': True, 'resume_pending': list(self.controller.data['heating_resume'])}

    async def async_turn_on(self, **kwargs):
        await self.controller.async_enable_space_heating(True)

    async def async_turn_off(self, **kwargs):
        await self.controller.async_enable_space_heating(False)
