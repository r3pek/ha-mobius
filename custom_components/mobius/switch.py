"""Switch entities: Advanced Features toggles, lunar phases, and the tank's
time sync and automatic restart settings."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MobiusRuntimeData
from .const import CONF_DEVICES, CONF_PAN_ID, DOMAIN
from .coordinator import MobiusDeviceCoordinator
from .entity import (
    MobiusAdvancedFeatureEntity, async_run_on_device, build_advanced_feature_entities,
    async_add_device_entities, entry_tank_identifier,
)
from .gateway_registry import GatewayRegistry, RestartPolicy


class MobiusAdvancedFeatureSwitch(MobiusAdvancedFeatureEntity, SwitchEntity):
    """A boolean Advanced Features field."""

    @property
    def is_on(self) -> bool | None:
        return self._current_raw()

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set_raw(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set_raw(False)


class LocalControlEnabledSwitch(MobiusAdvancedFeatureSwitch):
    """VorTech "Local Control"."""

    def __init__(self, coordinator, serial, device_info):
        super().__init__(coordinator, serial, "local_control_enabled", "mdi:gesture-tap", device_info)


class FanShutdownEnabledSwitch(MobiusAdvancedFeatureSwitch):
    """Radion "Fan Shutdown"."""

    def __init__(self, coordinator, serial, device_info):
        super().__init__(coordinator, serial, "fan_shutdown_enabled", "mdi:fan-off", device_info)


def _build_advanced_feature_switches(coordinator, serial, device_info, data) -> list[MobiusAdvancedFeatureSwitch]:
    return build_advanced_feature_entities(coordinator, serial, device_info, data, {
        "local_control_enabled": LocalControlEnabledSwitch,
        "fan_shutdown_enabled": FanShutdownEnabledSwitch,
    })


class TimeSyncSwitch(SwitchEntity, RestoreEntity):
    """
    Enables the tank's automatic clock and time zone sync (__init__.py's
    _async_check_tank_time(), which reads MobiusRuntimeData.time_sync_enabled).
    On the tank device. A local setting, restored after a restart; on by
    default.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, tank_identifier: tuple[str, str]) -> None:
        self.entity_description = SwitchEntityDescription(
            key="time_sync_enabled", translation_key="time_sync_enabled", icon="mdi:clock-check-outline",
        )
        self._attr_unique_id = f"{entry.entry_id}_time_sync_enabled"
        self._attr_device_info = DeviceInfo(identifiers={tank_identifier})
        self._entry = entry
        self._attr_is_on = True

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Nothing this entity sets up depends on its entity ID, so Home
        Assistant (2026.11+) can rename it in place instead of removing and
        re-adding it."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._attr_is_on = last_state.state == "on"
        runtime: MobiusRuntimeData = self._entry.runtime_data
        runtime.time_sync_enabled = self._attr_is_on

    async def _async_set(self, value: bool) -> None:
        self._attr_is_on = value
        self._entry.runtime_data.time_sync_enabled = value
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)


class RestartPolicySwitch(SwitchEntity, RestoreEntity):
    """
    A field of the tank's RestartPolicy (see "Automatic restarts" in
    gateway_registry.py). On the tank device. A local setting, restored after
    a restart; the policy's own default until it is changed.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(
        self, entry: ConfigEntry, tank_identifier: tuple[str, str], registry: GatewayRegistry, pan_id: int,
        key: str, policy_field: str, icon: str,
    ) -> None:
        self.entity_description = SwitchEntityDescription(key=key, translation_key=key, icon=icon)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={tank_identifier})
        self._registry = registry
        self._pan_id = pan_id
        self._policy_field = policy_field
        self._attr_is_on = getattr(RestartPolicy(), policy_field)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """See TimeSyncSwitch.async_entity_id_changed()."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state in (STATE_ON, STATE_OFF):
            self._attr_is_on = last_state.state == STATE_ON
        self._apply()

    def _apply(self) -> None:
        self._registry.update_restart_policy(self._pan_id, **{self._policy_field: self._attr_is_on})

    async def _async_set(self, value: bool) -> None:
        self._attr_is_on = value
        self._apply()
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)


class LunarPhasesEnabledSwitch(CoordinatorEntity[MobiusDeviceCoordinator], SwitchEntity):
    """
    LunarPhasesEnabled (907) of one light: the app's "Lunar" chip in the
    light schedule editor. The current moon phase and day are attributes.

    The app's chip writes the value to every light of the tank; here each
    light has its own switch.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "lunar_phases_enabled"
    _attr_icon = "mdi:moon-waning-crescent"

    def __init__(self, coordinator: MobiusDeviceCoordinator, serial: str, device_info: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._serial = serial
        self._attr_unique_id = f"{serial}_lunar_phases_enabled"
        self._attr_device_info = device_info

    @property
    def is_on(self) -> bool | None:
        return (self.coordinator.data or {}).get("lunar_enabled")

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        return {"phase": data.get("moon_phase_name"), "phase_day": data.get("lunar_phase_day")}

    async def _async_set(self, value: bool) -> None:
        await async_run_on_device(
            self.coordinator, lambda device: device.set_lunar_enabled(value),
            f"Failed to set lunar_phases_enabled on {self._serial}",
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    tank_identifier = entry_tank_identifier(entry)
    entities: list[SwitchEntity] = [TimeSyncSwitch(entry, tank_identifier)]
    pan_id = entry.data.get(CONF_PAN_ID)
    # Only a device reached through another one is restarted.
    if pan_id is not None and len(entry.data.get(CONF_DEVICES, [])) > 1:
        registry = hass.data[DOMAIN]["gateway_registry"]
        entities += [
            RestartPolicySwitch(
                entry, tank_identifier, registry, pan_id, "automatic_restarts", "enabled", "mdi:restart",
            ),
            RestartPolicySwitch(
                entry, tank_identifier, registry, pan_id, "automatic_pump_restarts", "restart_pumps",
                "mdi:restart-alert",
            ),
        ]
    async_add_entities(entities)
    async_add_device_entities(hass, entry, async_add_entities, _build_device_switches)


def _build_device_switches(coordinator, serial, device_info, data) -> list[SwitchEntity]:
    entities = _build_advanced_feature_switches(coordinator, serial, device_info, data)
    # Lights that support LunarPhasesEnabled.
    if data.get("support") == "light" and data.get("lunar_supported"):
        entities.append(LunarPhasesEnabledSwitch(coordinator, serial, device_info))
    return entities
