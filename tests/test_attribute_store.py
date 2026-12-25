"""Supported attribute tables kept across Home Assistant restarts."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mobius.relay import RelayedMobiusDevice

from custom_components.mobius import attribute_store
from custom_components.mobius.const import DOMAIN
from custom_components.mobius.coordinator import MobiusDeviceCoordinator
from custom_components.mobius.gateway_registry import GatewayRegistry

PAN_ID = 0x1BE1
GOOD_POLL = {"model_raw": 1, "serial": "radion"}


@pytest.fixture
async def tank(hass):
    """nero is the gateway; vectra has the best RSSI of the others."""
    registry = GatewayRegistry(hass, MagicMock(), election_settle_seconds=0)
    for serial, rssi in (("nero", -40), ("vectra", -50), ("versa", -60), ("radion", -70)):
        await registry.join(PAN_ID, serial, rssi=rssi)
    group = registry.group(PAN_ID)
    assert group.gateway_serial == "nero"
    return registry, group


def _forget_loaded_tables(hass):
    """What a restart does to the tables in memory."""
    hass.data[DOMAIN].pop("attribute_tables")


async def _poll(hass, registry, group, coordinator, times, probe=None, **fetch_all):
    with patch("custom_components.mobius.coordinator._fetch_all", AsyncMock(**fetch_all)) as fetch, \
            patch.object(MobiusDeviceCoordinator, "async_get_connected_device", AsyncMock()), \
            patch.object(MobiusDeviceCoordinator, "_resolve_own_mesh_peer", AsyncMock()), \
            patch.object(RelayedMobiusDevice, "get_attribute", probe or AsyncMock(return_value=[b"\x01"])):
        for _ in range(times):
            group.gateway_connection = MagicMock(
                is_connected=True, ensure_connected=AsyncMock(), disconnect=AsyncMock(),
            )
            await coordinator.async_refresh()
    return fetch


def _coordinator(hass, registry, serial="radion"):
    return MobiusDeviceCoordinator(hass, MagicMock(), registry, serial, PAN_ID)


async def test_attribute_table_is_kept_across_restarts(hass, tank, hass_storage):
    registry, group = tank
    first = _coordinator(hass, registry)

    async def read_table(*_args, **kwargs):
        kwargs["configuration_cache"].supported_attributes_crc = 0x1234
        return GOOD_POLL, {1, 2}, True, None, None

    await _poll(hass, registry, group, first, 1, side_effect=read_table)
    assert first.last_update_success
    assert hass_storage[attribute_store.STORAGE_KEY]["data"] == {"radion": {"ids": [1, 2], "crc": 0x1234}}

    _forget_loaded_tables(hass)
    second = _coordinator(hass, registry)
    fetch = await _poll(hass, registry, group, second, 1, return_value=(GOOD_POLL, {1, 2}, True, None, None))
    assert fetch.await_args.kwargs["cached_supported_attribute_ids"] == {1, 2}
    # The poll compares the device's checksum with this one.
    assert second.configuration_cache.supported_attributes_crc == 0x1234


async def test_a_changed_table_is_dropped(hass, tank):
    registry, group = tank
    await attribute_store.async_set(hass, "radion", {1, 2}, 0x1234)
    coordinator = _coordinator(hass, registry)
    # _fetch_all() returns None for a table the poll found changed.
    await _poll(hass, registry, group, coordinator, 1, return_value=(GOOD_POLL, None, True, None, None))
    assert await attribute_store.async_get(hass, "radion") == (None, None, None)


async def test_a_table_without_checksum_and_firmware_is_not_kept(hass, tank, hass_storage):
    """Nothing would notice when it changes."""
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    await _poll(hass, registry, group, coordinator, 1, return_value=(GOOD_POLL, {1, 2}, True, None, None))
    assert coordinator._supported_attribute_ids == {1, 2}
    assert attribute_store.STORAGE_KEY not in hass_storage

    coordinator.forget_cached_data()
    assert coordinator._supported_attribute_ids is None


async def test_a_device_without_a_checksum_is_kept_by_firmware(hass, tank, hass_storage):
    """Nero 5 and Versa don't have SupportedAttributesCRC."""
    registry, group = tank
    poll = {**GOOD_POLL, "sw_version": "2.3.15"}
    first = _coordinator(hass, registry)
    await _poll(hass, registry, group, first, 1, return_value=(poll, {1, 2}, True, None, None))
    assert hass_storage[attribute_store.STORAGE_KEY]["data"] == {"radion": {"ids": [1, 2], "firmware": "2.3.15"}}
    first.forget_cached_data()
    assert first._supported_attribute_ids == {1, 2}

    _forget_loaded_tables(hass)
    second = _coordinator(hass, registry)
    fetch = await _poll(hass, registry, group, second, 1, return_value=(poll, {1, 2}, True, None, None))
    assert fetch.await_args.kwargs["cached_supported_attribute_ids"] == {1, 2}

    # A poll that couldn't read the version says nothing about the table.
    await _poll(hass, registry, group, second, 1, return_value=(GOOD_POLL, {1, 2}, True, None, None))
    assert second._supported_attribute_ids == {1, 2}


async def test_a_firmware_update_drops_a_table_without_a_checksum(hass, tank):
    registry, group = tank
    await attribute_store.async_set(hass, "radion", {1, 2}, firmware="2.3.15")
    updated = {**GOOD_POLL, "sw_version": "2.4.0"}
    coordinator = _coordinator(hass, registry)
    await _poll(hass, registry, group, coordinator, 1, return_value=(updated, {1, 2}, True, None, None))
    assert await attribute_store.async_get(hass, "radion") == (None, None, None)

    fetch = await _poll(hass, registry, group, coordinator, 1, return_value=(updated, {1, 2, 3}, True, None, None))
    assert fetch.await_args.kwargs["cached_supported_attribute_ids"] is None
    assert await attribute_store.async_get(hass, "radion") == ({1, 2, 3}, None, "2.4.0")
