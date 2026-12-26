"""End-to-end tests for switch.py's LocalControlEnabled/FanShutdownEnabled
entities -- replacing sensor.py's own former, now-removed read-only
sensors of the same names, once python-mobius grew write support."""

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from tests.common import MockConfigEntry

from mobius import Tank, AdvancedFeatures, MetadataSnapshot

from tests.fake_full_poll import full_poll_from_reads
from custom_components.mobius import switch as switch_platform
from custom_components.mobius.const import DOMAIN, CONF_SERIAL, CONF_PAN_ID, CONF_DEVICES
from custom_components.mobius.gateway_registry import GatewayRegistry, RestartPolicy

PAN_ID = 0x3D0F
PUMP_ADDRESS = "AA:AA:AA:AA:AA:01"
PUMP_SERIAL = "00000000000001"


def _minimal_pump_device(advanced_features_dict):
    """Just enough mocked out for setup to succeed -- these tests care
    about the switch entities specifically, not the rest of a pump's
    own sensor set (already covered by test_sensor.py)."""
    device = MagicMock()
    device.serial = PUMP_SERIAL
    device.get_device_info = AsyncMock(return_value={
        "model_raw": 42, "model": "VorTechMP40wG3QD", "manufacturer": "EcoTech Marine",
        "name": "MP40QD Right", "serial": PUMP_SERIAL,
        "primitive_type": "VorTechV1", "error_state": "NoError", "mac_address": None,
    })
    device.get_pump_telemetry = AsyncMock(return_value={
        "speed": 447, "speed_percent": 44.7, "gph": 2272,
        "gph_reliable": True, "minimum_gph": 200, "maximum_gph": 2500,
    })
    device.get_battery_backup_info = AsyncMock(return_value=None)
    device.get_boosted_battery_info = AsyncMock(return_value=None)
    device.get_operation_state = AsyncMock()
    device.get_operation_state.return_value.name = "Schedule"
    fake_point = MagicMock()
    fake_point.time_minutes = 0
    fake_point.pump.mode.name = "TidalSwell"
    fake_point.pump.params = {}
    device.get_pump_schedule = AsyncMock(return_value=[fake_point] * 11)
    device.get_current_pump_block = AsyncMock(return_value=fake_point)
    device.get_metadata_batch = AsyncMock(return_value=MetadataSnapshot(
        advanced_features=AdvancedFeatures(**advanced_features_dict),
        calibration=None, hardware_info={}, firmware_versions={}, supported_channels=[],
        error_state=None, epoch=None, local_time=None, tz_offset=None,
    ))
    device.get_firmware_versions = AsyncMock(return_value={})
    device.get_hardware_info = AsyncMock(return_value={})
    device.get_own_mesh_address = AsyncMock(
        return_value=bytes.fromhex("fdaaaaaaaaaaaaaa000000fffe001234")
    )
    full_poll_from_reads(device)
    return device


@contextlib.asynccontextmanager
async def _pump_entry(hass, advanced_features_dict, set_advanced_features_mock=None):
    """Keeps the connection-mocking patches active for the WHOLE test
    body, not just initial setup -- a successful write triggers
    coordinator.async_request_refresh(), which reconnects and would
    otherwise fall through to real (unmocked) BLE discovery once the
    patches have already exited."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_PAN_ID: PAN_ID,
            CONF_DEVICES: [{CONF_SERIAL: PUMP_SERIAL, "address": PUMP_ADDRESS}],
        },
        unique_id=PUMP_SERIAL,
    )
    entry.add_to_hass(hass)
    device = _minimal_pump_device(advanced_features_dict)
    if set_advanced_features_mock is not None:
        device.set_advanced_features = set_advanced_features_mock

    with patch(
        "custom_components.mobius.coordinator.MobiusConnectionManager.ensure_connected",
        AsyncMock(return_value=device),
    ), patch(
        "custom_components.mobius.discover_tank_for_serial",
        AsyncMock(return_value=Tank(prefix=None, peers=[])),
    ), patch(
        "custom_components.mobius.discover_mesh_address",
        AsyncMock(return_value=bytes.fromhex("fdaaaaaaaaaaaaaa000000fffe001234")),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, device


@pytest.mark.asyncio
async def test_local_control_switch_reflects_current_state(hass):
    """VorTech-relevant -- a pump reporting LocalControlEnabled=True
    should show up as an ON switch, in the CONFIGURATION category (not
    DIAGNOSTIC, unlike the read-only sensor this replaces). Entity_id
    suffix is "local_control" (from the entity's own friendly name,
    "Local control"), not "local_control_enabled" (the translation_key/
    unique_id suffix) -- confirmed by checking the real created entity,
    not assumed."""
    async with _pump_entry(hass, {
        "local_control_enabled": True, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }):
        state = hass.states.get("switch.mp40qd_right_local_control")
        assert state is not None
        assert state.state == "on"


@pytest.mark.asyncio
async def test_fan_shutdown_switch_not_created_when_unsupported_pump(hass):
    """A pump (VorTech-style) never reports FanShutdownEnabled (that's
    Radion-relevant) -- confirms no switch entity gets created for it,
    matching the same per-attribute gating the sensors this replaces
    already had."""
    async with _pump_entry(hass, {
        "local_control_enabled": True, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }):
        assert hass.states.get("switch.mp40qd_right_fan_shutdown") is None


@pytest.mark.asyncio
async def test_time_sync_switch_created_on_tank_device_and_defaults_on(hass):
    """Attached to the synthetic TANK device (see __init__.py's own
    tank_device_identifier()), not the pump itself -- confirmed by
    checking the entity_id, which comes from the tank's own name
    ("Mock Title" here), not the pump's own ("MP40QD Right")."""
    async with _pump_entry(hass, {
        "local_control_enabled": True, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }) as (entry, device):
        state = hass.states.get("switch.mock_title_time_sync")
        assert state is not None
        assert state.state == "on"
        assert entry.runtime_data.time_sync_enabled is True


@pytest.mark.asyncio
async def test_turning_off_time_sync_switch_disables_it_on_the_runtime_data(hass):
    """The actual point of this whole entity: _async_sync_tank_time()
    (in __init__.py) reads MobiusRuntimeData.time_sync_enabled before
    every scheduled write -- confirms toggling the switch off actually
    updates that shared field, not just the switch's own displayed
    state."""
    async with _pump_entry(hass, {
        "local_control_enabled": True, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }) as (entry, device):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": "switch.mock_title_time_sync"}, blocking=True,
        )

        state = hass.states.get("switch.mock_title_time_sync")
        assert state.state == "off"
        assert entry.runtime_data.time_sync_enabled is False

        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": "switch.mock_title_time_sync"}, blocking=True,
        )
        assert hass.states.get("switch.mock_title_time_sync").state == "on"
        assert entry.runtime_data.time_sync_enabled is True


@pytest.mark.asyncio
async def test_turning_on_switch_calls_set_advanced_features(hass):
    set_mock = AsyncMock(return_value={"local_control_enabled": None})
    async with _pump_entry(hass, {
        "local_control_enabled": False, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }, set_advanced_features_mock=set_mock):
        await hass.services.async_call(
            "switch", "turn_on",
            {"entity_id": "switch.mp40qd_right_local_control"},
            blocking=True,
        )

        set_mock.assert_awaited_once_with(local_control_enabled=True)


@pytest.mark.asyncio
async def test_device_rejected_write_raises_home_assistant_error(hass):
    """A real, expected outcome: the device itself rejects the write
    (e.g. unsupported/read-only on this specific device) -- confirms
    this surfaces as a HomeAssistantError, not a silent no-op or an
    unhandled exception."""
    set_mock = AsyncMock(return_value={"local_control_enabled": IOError("rejected")})
    async with _pump_entry(hass, {
        "local_control_enabled": False, "auto_dim_timeout": None,
        "max_fan_speed": None, "fan_shutdown_enabled": None,
    }, set_advanced_features_mock=set_mock):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "switch", "turn_on",
                {"entity_id": "switch.mp40qd_right_local_control"},
                blocking=True,
            )


# --------------------------------------------------------------------------
# LunarPhasesEnabledSwitch -- confirmed against the app's own "Lunar"
# chip on the light schedule editor. Direct-instantiation tests (same
# approach as test_sensor.py's own TestScheduleIntensitySensor) rather
# than a full config-entry setup, since these only need to confirm
# is_on/turn_on/turn_off, not entity registration.
# --------------------------------------------------------------------------

class TestLunarPhasesEnabledSwitch:
    def _make_switch(self, lunar_enabled):
        from custom_components.mobius.switch import LunarPhasesEnabledSwitch

        switch = object.__new__(LunarPhasesEnabledSwitch)
        switch._serial = "SN1"
        switch.coordinator = MagicMock()
        switch.coordinator.data = {"lunar_enabled": lunar_enabled}
        switch.coordinator.async_get_connected_device = AsyncMock()
        switch.coordinator.async_request_refresh = AsyncMock()
        return switch

    def test_is_on_reflects_coordinator_data(self):
        assert self._make_switch(True).is_on is True
        assert self._make_switch(False).is_on is False

    def test_extra_state_attributes_exposes_phase_and_phase_day(self):
        switch = self._make_switch(True)
        switch.coordinator.data.update({"moon_phase_name": "Waning Gibbous", "lunar_phase_day": 18})
        assert switch.extra_state_attributes == {"phase": "Waning Gibbous", "phase_day": 18}

    def test_extra_state_attributes_when_unsupported(self):
        switch = self._make_switch(None)
        assert switch.extra_state_attributes == {"phase": None, "phase_day": None}

    def test_is_on_none_when_not_yet_known(self):
        from custom_components.mobius.switch import LunarPhasesEnabledSwitch

        switch = object.__new__(LunarPhasesEnabledSwitch)
        switch.coordinator = MagicMock()
        switch.coordinator.data = {}
        assert switch.is_on is None

    @pytest.mark.asyncio
    async def test_turn_on_calls_set_lunar_enabled_true(self):
        switch = self._make_switch(False)
        device = AsyncMock()
        switch.coordinator.async_get_connected_device.return_value = device

        await switch.async_turn_on()

        device.set_lunar_enabled.assert_awaited_once_with(True)
        switch.coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_turn_off_calls_set_lunar_enabled_false(self):
        switch = self._make_switch(True)
        device = AsyncMock()
        switch.coordinator.async_get_connected_device.return_value = device

        await switch.async_turn_off()

        device.set_lunar_enabled.assert_awaited_once_with(False)

    @pytest.mark.asyncio
    async def test_write_failure_raises_home_assistant_error(self):
        switch = self._make_switch(False)
        device = AsyncMock()
        device.set_lunar_enabled.side_effect = IOError("device returned FSCI status Failed")
        switch.coordinator.async_get_connected_device.return_value = device

        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()


class TestRestartPolicySwitches:
    """The tank's automatic restart settings (gateway_registry.RestartPolicy)."""

    async def _setup(self, hass, registry, serials=("a", "b"), last_states=None):
        """{key: switch} of a tank, added with the given restored states."""
        hass.data.setdefault(DOMAIN, {})["gateway_registry"] = registry
        entry = MockConfigEntry(domain=DOMAIN, data={
            CONF_PAN_ID: PAN_ID, CONF_DEVICES: [{CONF_SERIAL: serial} for serial in serials],
        })
        entities = []
        with patch("custom_components.mobius.switch.async_add_device_entities"):
            await switch_platform.async_setup_entry(hass, entry, entities.extend)
        switches = {
            e.entity_description.key: e for e in entities if isinstance(e, switch_platform.RestartPolicySwitch)
        }
        for key, switch in switches.items():
            switch.async_write_ha_state = MagicMock()
            state = (last_states or {}).get(key)
            restored = None if state is None else State(f"switch.{key}", state)
            with patch.object(switch, "async_get_last_state", AsyncMock(return_value=restored)):
                await switch.async_added_to_hass()
        return switches

    async def test_defaults_and_changes_reach_the_tank(self, hass):
        registry = GatewayRegistry(hass, MagicMock(), election_settle_seconds=0)
        await registry.join(PAN_ID, "a")
        group = registry.group(PAN_ID)

        switches = await self._setup(hass, registry)
        assert {key: switch.is_on for key, switch in switches.items()} == {
            "automatic_restarts": True, "automatic_pump_restarts": False,
        }
        assert group.restart_policy == RestartPolicy()

        await switches["automatic_restarts"].async_turn_off()
        await switches["automatic_pump_restarts"].async_turn_on()
        assert group.restart_policy == RestartPolicy(enabled=False, restart_pumps=True)

    async def test_settings_are_restored_before_the_tank_has_a_group(self, hass):
        registry = GatewayRegistry(hass, MagicMock(), election_settle_seconds=0)
        switches = await self._setup(hass, registry, last_states={
            "automatic_restarts": "off", "automatic_pump_restarts": "unavailable",
        })
        assert not switches["automatic_restarts"].is_on

        await registry.join(PAN_ID, "a")
        assert registry.group(PAN_ID).restart_policy == RestartPolicy(enabled=False, restart_pumps=False)

    async def test_a_single_device_has_none(self, hass):
        registry = GatewayRegistry(hass, MagicMock(), election_settle_seconds=0)
        assert await self._setup(hass, registry, serials=("a",)) == {}
