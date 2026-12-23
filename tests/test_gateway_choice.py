"""Moving to a gateway through which the tank's devices can be polled."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mobius.relay import RelayedMobiusDevice

from custom_components.mobius.const import (
    BATCH_FAILURE_THRESHOLD, GATEWAY_FAILURE_THRESHOLD, UNPOLLABLE_VIA_GATEWAY_POLLS,
)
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


async def _unpollable(registry, group, serial):
    return await registry.record_unpollable_via_gateway(PAN_ID, serial, group.generation)


async def test_moves_to_an_untried_gateway(tank):
    registry, group = tank
    assert await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"


async def test_settles_on_the_gateway_that_covers_the_most_members(tank):
    registry, group = tank
    group.unpollable_via = {
        "nero": {"versa"}, "vectra": {"radion"}, "versa": {"nero", "vectra"}, "radion": {"nero", "vectra"},
    }
    assert await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"
    # vectra fails one member, no other fails fewer: it stays.
    generation = group.generation
    assert not await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"
    assert group.generation == generation


async def test_a_success_clears_the_record(tank):
    registry, group = tank
    group.unpollable_via = {"nero": {"radion"}}
    registry.record_relay_success(PAN_ID, "radion")
    assert group.unpollable_via["nero"] == set()


async def test_a_stale_report_is_ignored(tank):
    registry, group = tank
    assert not await registry.record_unpollable_via_gateway(PAN_ID, "radion", group.generation - 1)
    assert group.gateway_serial == "nero"
    assert not group.unpollable_via


async def test_a_member_that_failed_as_gateway_is_chosen_last(tank):
    registry, group = tank
    await _unpollable(registry, group, "radion")
    for _ in range(GATEWAY_FAILURE_THRESHOLD):
        await registry.record_gateway_failure(PAN_ID, group.generation)
    assert group.failed_as_gateway == {"vectra"}
    # versa is untried; nero fails radion.
    assert group.gateway_serial == "versa"
    registry.record_gateway_success(PAN_ID)
    assert group.failed_as_gateway == {"vectra"}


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


async def test_unreadable_attribute_table_moves_the_gateway(hass, tank):
    """The lights after a restart: small reads work through the gateway, the
    attribute table times out every time."""
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    error = IOError("already timed out earlier this poll cycle")

    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS - 1, side_effect=error)
    assert group.gateway_serial == "nero"
    await _poll(hass, registry, group, coordinator, 1, side_effect=error)
    assert group.gateway_serial == "vectra"
    assert group.members["radion"].consecutive_relay_failures == 0


async def test_an_empty_poll_counts_as_failed(hass, tank):
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    empty = ({"model_raw": None, "serial": None}, None, True, None, None)
    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS, return_value=empty)
    assert not coordinator.last_update_success
    assert group.gateway_serial == "vectra"


async def test_failing_batches_disable_batching_before_the_gateway_moves(hass, tank):
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    coordinator._supported_attribute_ids = {1}

    fetch = await _poll(hass, registry, group, coordinator, BATCH_FAILURE_THRESHOLD + 1, side_effect=IOError("x"))
    assert [c.kwargs["batch_disabled"] for c in fetch.await_args_list] == [False] * BATCH_FAILURE_THRESHOLD + [True]
    assert group.gateway_serial == "nero"
    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS - 1, side_effect=IOError("x"))
    assert group.gateway_serial == "vectra"
