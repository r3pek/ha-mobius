"""
Data update coordinator, one per Mobius device.

Devices with the same pan_id (Thread mesh, "tank") share one BLE
connection, held by the group's gateway (see gateway_registry.py). Each poll
fetches status and schedule data together.

## Gateway vs. relayed reads

Every poll checks whether this device is currently its group's gateway
(PanGroup.gateway_serial). The gateway reads over the shared
MobiusConnectionManager directly; every other device reads through a
RelayedMobiusDevice on that connection, addressed to its cached mesh-local
address (discovered on demand if missing, see _resolve_own_mesh_peer()).
Because this is decided per poll, a gateway change takes effect on the next
poll.

## Failure handling

A failed read keeps returning the last good data until
MARK_UNAVAILABLE_AFTER has passed without a successful read; only then is
UpdateFailed raised. A failed read marks the connection disconnected so the
next poll reconnects.

Gateway read failures are reported to the registry
(record_gateway_failure()), which promotes another member after
GATEWAY_FAILURE_THRESHOLD failures. Relayed read failures are counted per
target (record_relay_failure(), RELAY_FAILURE_THRESHOLD) and never mark the
shared connection disconnected. When the registry decides on an automatic
restart, it runs in the background (async_run_restart()).

Reconnecting resolves the device's current address from its serial using
Home Assistant's Bluetooth cache (not an independent BleakScanner, which
would conflict with Home Assistant's Bluetooth manager). BLE addresses are
not stable; the serial is the device identity (see python-mobius
documentation/12-device-identity-and-address-stability.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import asdict
from datetime import timedelta
from typing import Any, Awaitable, Callable, Iterable, Optional, TypeVar

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from mobius import (
    ConfigurationCache, MobiusDevice, RelayedMobiusDevice, MeshPeer, PrimitiveType, Model, Tank, is_bluetooth_only,
    parse_advertisement, discover_tank,
    LIGHT_PRIMITIVES, PUMP_PRIMITIVES, PRIMITIVE_SIZE, C2Attribute,
    enum_or_none, pump_params_to_dict, support_tier, get_active_pump_block,
    firmware_label,
)

from bleak.exc import BleakCharacteristicNotFoundError
from bleak_retry_connector import clear_cache as clear_bluez_service_cache

from .const import (
    ADVERTISEMENT_MAX_AGE, BATCH_FAILURE_THRESHOLD, CLOCK_DRIFT_MAX_POLL_SECONDS, CONNECT_TIMEOUT, DOMAIN, GATEWAY_GONE_AFTER,
    MARK_UNAVAILABLE_AFTER, MESH_LIST_FRESH_FOR_FAILURES, POLL_INTERVAL, RELAY_PROBE_TIMEOUT,
    STATIC_REFRESH_INTERVAL, UNPOLLABLE_VIA_GATEWAY_POLLS,
)
from . import attribute_store
from .gateway_registry import GatewayRegistry, PanGroup, RestartAction, params_with_parent_serial

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


def _moon_phase_bucket(current_day: int) -> int:
    """Index (0-5) of the moon phase shown for `current_day` (0-29, days
    since new moon, see lunar_days_into_phase()). The app uses six phases:
    <=0 or >=29 new, 1-7 waxing crescent, 8-13 waxing gibbous, 14-15 full,
    16-21 waning gibbous, 22-28 waning crescent."""
    if current_day <= 0 or current_day >= 29:
        return 0
    if current_day <= 7:
        return 1
    if current_day <= 13:
        return 2
    if current_day <= 15:
        return 3
    if current_day <= 21:
        return 4
    return 5


_MOON_PHASE_ICONS = [
    "mdi:moon-new", "mdi:moon-waxing-crescent", "mdi:moon-waxing-gibbous",
    "mdi:moon-full", "mdi:moon-waning-gibbous", "mdi:moon-waning-crescent",
]
# English names used by the app. Used for an attribute value; the schedule
# card localizes the phase from the icon instead.
_MOON_PHASE_NAMES = [
    "New Moon", "Waxing Crescent", "Waxing Gibbous", "Full Moon", "Waning Gibbous", "Waning Crescent",
]


def moon_phase_icon(current_day: int) -> str:
    return _MOON_PHASE_ICONS[_moon_phase_bucket(current_day)]


def moon_phase_name(current_day: int) -> str:
    return _MOON_PHASE_NAMES[_moon_phase_bucket(current_day)]


_ADVERTISEMENT_MAX_AGE_SECONDS = ADVERTISEMENT_MAX_AGE.total_seconds()


def _find_in_bluetooth_cache(
    hass: HomeAssistant, serial: str, max_age: Optional[float] = _ADVERTISEMENT_MAX_AGE_SECONDS,
):
    """The connectable BluetoothServiceInfoBleak most recently advertising
    `serial`, or None. Only advertisements received within `max_age`
    seconds count (ADVERTISEMENT_MAX_AGE; None: any age): Home Assistant
    keeps a device's last advertisement for minutes after it is gone, and
    connecting to such an entry fails only after a long timeout."""
    now = bluetooth.MONOTONIC_TIME()
    newest, newest_time = None, None
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        parsed = parse_advertisement(info.manufacturer_data)
        if not parsed or parsed.serial != serial:
            continue
        if max_age is not None and now - info.time > max_age:
            continue
        if newest is None or info.time > newest_time:
            newest, newest_time = info, info.time
    return newest


def advertising_rssi(hass: HomeAssistant, serial: str) -> Optional[int]:
    """RSSI of `serial`'s advertisement if it is advertising now (see
    _find_in_bluetooth_cache()), else None. Also None when the Bluetooth
    cache can't be read."""
    try:
        info = _find_in_bluetooth_cache(hass, serial)
    except Exception:
        return None
    return info.rssi if info is not None else None


def is_advertising(hass: HomeAssistant, serial: str) -> bool:
    """Whether `serial` advertised within ADVERTISEMENT_MAX_AGE."""
    return advertising_rssi(hass, serial) is not None


def advertised_as_bluetooth_only(hass: HomeAssistant, serial: str) -> Optional[bool]:
    """Whether the device advertising `serial` is Bluetooth-only (not on its
    tank's Thread mesh, see python-mobius is_bluetooth_only()), from its
    advertisement in Home Assistant's Bluetooth cache. None when it isn't
    in the cache, or when the cache can't be read (a poll doesn't depend
    on this lookup)."""
    try:
        info = _find_in_bluetooth_cache(hass, serial, max_age=None)
    except Exception:
        return None
    parsed = parse_advertisement(info.manufacturer_data) if info is not None else None
    return None if parsed is None else parsed.bluetooth_only


async def _find_in_bluetooth_cache_with_active_scan_fallback(hass: HomeAssistant, serial: str):
    """_find_in_bluetooth_cache(), requesting a one-shot active scan and
    looking again if the first lookup finds nothing. A device can be missing
    from the cache for a long time with passive scanning only. Home
    Assistant merges concurrent active-scan requests into one scan."""
    info = _find_in_bluetooth_cache(hass, serial)
    if info is not None:
        return info

    await bluetooth.async_request_active_scan(hass)
    info = _find_in_bluetooth_cache(hass, serial)
    if info is not None:
        _LOGGER.debug("%s found after requesting a one-shot active scan", serial)
    return info


async def _resolve_connectable_ble_device(hass: HomeAssistant, serial: str):
    """The connectable BLEDevice currently advertising `serial`, or None.
    Logs why it couldn't be found: not advertising at all (out of range,
    powered off, or no connectable scanner) vs. advertising but not
    connectable from here."""
    info = await _find_in_bluetooth_cache_with_active_scan_fallback(hass, serial)
    if info is None:
        _LOGGER.debug(
            "%s not found in Home Assistant's own Bluetooth cache, even after "
            "requesting an active scan (%d connectable scanner(s) currently registered)",
            serial, bluetooth.async_scanner_count(hass, connectable=True),
        )
        return None
    ble_device = bluetooth.async_ble_device_from_address(hass, info.address, connectable=True)
    if ble_device is None:
        _LOGGER.debug(
            "%s found in Home Assistant's advertisement cache at %s, but not "
            "currently connectable from here", serial, info.address,
        )
    else:
        _LOGGER.debug("%s currently advertising at %s", serial, info.address)
    return ble_device


class DeviceNotAdvertising(UpdateFailed):
    """The device isn't advertising (powered off or out of Bluetooth range),
    so there is nothing to connect to."""


class GatewayReplaced(UpdateFailed):
    """A connection was requested from a gateway connection that has been
    replaced by another gateway's."""


class GatewayDown(UpdateFailed):
    """A relayed poll was skipped because the gateway isn't connected; the
    gateway's own poll reconnects it."""


class DeviceAbsent(UpdateFailed):
    """The poll was skipped because the device is absent (see
    MobiusDeviceCoordinator._is_absent())."""


def _is_missing_characteristic(err: BaseException) -> bool:
    """Whether `err` (or its cause) is a Mobius characteristic missing from
    the connected device's services, which a stale BlueZ service cache
    causes."""
    while err is not None:
        if isinstance(err, BleakCharacteristicNotFoundError) or (
            "Characteristic" in str(err) and "was not found" in str(err)
        ):
            return True
        err = err.__cause__
    return False


async def _connect(ble_device, serial: Optional[str]) -> MobiusDevice:
    """
    A connected MobiusDevice for `ble_device`. When the Mobius
    characteristics are missing after connecting, the adapter's cached
    services for the address are out of date (seen with a local BlueZ
    adapter): the cache is cleared and the connection tried once more.
    Clearing only works for local BlueZ adapters; through a proxy the
    second attempt meets the same cache.
    """
    device = MobiusDevice(ble_device, serial=serial, connect_timeout=CONNECT_TIMEOUT)
    try:
        await device.connect()
        return device
    except Exception as err:
        if not _is_missing_characteristic(err):
            raise
        cleared = False
        with contextlib.suppress(Exception):
            cleared = await clear_bluez_service_cache(ble_device.address)
        _LOGGER.info(
            "%s (%s): the Mobius characteristics were missing after connecting -- %s and "
            "connecting once more", serial or ble_device.address, ble_device.address,
            "cleared the adapter's cached services" if cleared
            else "couldn't clear the cached services (not a local BlueZ adapter?)",
        )
    device = MobiusDevice(ble_device, serial=serial, connect_timeout=CONNECT_TIMEOUT)
    await device.connect()
    return device


async def _with_temporary_connection(
    hass: HomeAssistant, serial: str, semaphore: asyncio.Semaphore,
    action: Callable[[MobiusDevice], Awaitable[_T]], what: str,
) -> Optional[_T]:
    """
    Connects briefly to the device advertising `serial`, runs `action` on
    it and disconnects. Returns None if the device can't be reached or the
    action fails.

    `semaphore` must be the shared connection semaphore
    (MAX_CONCURRENT_CONNECTIONS): these connections are separate from the
    gateway connections and would otherwise exceed the adapter's
    connection limit, breaking the gateway's connection.
    """
    ble_device = await _resolve_connectable_ble_device(hass, serial)
    if ble_device is None:
        return None
    try:
        async with semaphore:
            mdevice = await _connect(ble_device, None)
            try:
                return await action(mdevice)
            finally:
                with contextlib.suppress(Exception):
                    await mdevice.disconnect()
    except Exception as err:
        _LOGGER.debug("%s failed for %s: %s", what, serial, err)
        return None


def _restart_protected(data: dict[str, Any]) -> Optional[bool]:
    """Whether a polled device is left out of automatic restarts: a dosing
    pump, or a Vectra used as return pump. A Vectra whose setting wasn't read
    counts as one. None when the device type wasn't read."""
    primitive = data.get("primitive_type")
    if primitive is None:
        return None
    if primitive == PrimitiveType.VectraV1.name:
        return data.get("closed_loop") is not True
    return data.get("support") == "dose"


async def async_run_restart(hass: HomeAssistant, registry: GatewayRegistry, action: RestartAction) -> None:
    """
    Carries out a RestartAction from GatewayRegistry.record_relay_failure().
    Failures are logged, not raised: the escalation continues from the
    failure counts of later polls.

    A restart of the whole tank sends reboot_all() through the gateway.
    Otherwise each device is restarted through a brief direct connection,
    since the gateway can't reach it; if that fails, through the gateway.
    """
    group = registry.group(action.pan_id)
    if group is None or group.gateway_connection is None:
        _LOGGER.warning(
            "Automatic restart for pan_id %#06x skipped: the tank has no gateway", action.pan_id,
        )
        return
    if action.tank:
        try:
            gateway_device = await group.gateway_connection.ensure_connected()
            await gateway_device.reboot_all()
            _LOGGER.info("Tank restart sent through %s (pan_id %#06x)", group.gateway_serial, action.pan_id)
        except Exception as err:
            _LOGGER.warning("Tank restart for pan_id %#06x failed: %s", action.pan_id, err)
        return
    for serial in action.serials:
        await _restart_member(hass, registry, group, serial)


async def _restart_member(hass: HomeAssistant, registry: GatewayRegistry, group: PanGroup, serial: str) -> None:
    """reboot() on one member, directly if possible, else through the
    gateway. The gateway itself over its open connection."""
    member = group.members.get(serial)
    if member is not None:
        # Restarting several one by one can take longer than the window that
        # was started when it was decided.
        member.recovering_until = dt_util.utcnow() + group.restart_policy.recovery_window
    if serial == group.gateway_serial:
        try:
            gateway_device = await group.gateway_connection.ensure_connected()
            await gateway_device.reboot()
            _LOGGER.info("Restarted %s, the gateway", serial)
        except Exception as err:
            _LOGGER.warning("Automatic restart of %s, the gateway, failed: %s", serial, err)
        return
    restarted = False

    async def reboot(mdevice: MobiusDevice) -> None:
        nonlocal restarted
        await mdevice.reboot()
        # Set before the disconnect: the device may drop the connection
        # while rebooting, which is not a failure.
        restarted = True

    await _with_temporary_connection(hass, serial, registry.semaphore, reboot, f"Restart of {serial}")
    if restarted:
        _LOGGER.info("Restarted %s through a direct connection", serial)
        return

    if member is not None and member.mesh_address is not None and group.gateway_serial not in (None, serial):
        try:
            gateway_device = await group.gateway_connection.ensure_connected()
            peer = MeshPeer(serial=serial, address=member.mesh_address)
            await RelayedMobiusDevice(gateway_device, peer).reboot()
            _LOGGER.info("Restarted %s through gateway %s", serial, group.gateway_serial)
            return
        except Exception as err:
            _LOGGER.debug("Restart of %s through gateway %s failed: %s", serial, group.gateway_serial, err)
    _LOGGER.warning("Automatic restart of %s failed: not reachable directly or through the gateway", serial)


async def async_tank_broadcast(
    coordinators: Iterable["MobiusDeviceCoordinator"],
    action: Callable[[MobiusDevice], Awaitable[Any]],
    applies: Optional[Callable[["MobiusDeviceCoordinator"], bool]] = None,
) -> tuple[list[str], list[str]]:
    """
    A tank-wide write, sent the way the app sends one: `action` (a group
    write, e.g. start_scene(broadcast=True)) once through the first mesh
    device that accepts it, the gateway first, which reaches every device
    on the mesh; and once on each Bluetooth-only device, which the mesh
    write doesn't reach. `applies` limits the devices used.

    Returns (serials the action succeeded on, error messages). Mesh errors
    are only reported when every mesh device failed. Never raises.
    """
    selected = [c for c in coordinators if applies is None or applies(c)]
    mesh = sorted(
        (c for c in selected if not c.bluetooth_only),
        key=lambda c: not _is_current_gateway(c),
    )
    sent: list[str] = []
    errors: list[str] = []

    mesh_errors: list[str] = []
    for coordinator in mesh:
        try:
            await action(await coordinator.async_get_connected_device())
            sent.append(coordinator.serial)
            mesh_errors = []
            break
        except Exception as err:
            mesh_errors.append(f"{coordinator.serial}: {err}")
    errors += mesh_errors

    for coordinator in (c for c in selected if c.bluetooth_only):
        try:
            await action(await coordinator.async_get_connected_device())
            sent.append(coordinator.serial)
        except Exception as err:
            errors.append(f"{coordinator.serial}: {err}")
    return sent, errors


def _is_current_gateway(coordinator: "MobiusDeviceCoordinator") -> bool:
    group = coordinator.registry.group(coordinator.pan_id)
    return group is not None and group.gateway_serial == coordinator.serial


class MobiusConnectionManager:
    """The persistent MobiusDevice connection of a pan_id group's gateway,
    shared by every coordinator in the group (PanGroup.gateway_connection)."""

    def __init__(self, hass: HomeAssistant, serial: str, semaphore: asyncio.Semaphore):
        self.hass = hass
        self.serial = serial
        self._semaphore = semaphore
        self._device: Optional[MobiusDevice] = None
        # Coordinators relaying through this gateway must not reconnect it
        # concurrently.
        self._lock = asyncio.Lock()
        # Set when another gateway replaces this one (GatewayRegistry.
        # _assign_gateway()) or by close(): no more connection attempts, so
        # work started for this connection doesn't keep trying.
        self.retired = False
        # time.monotonic() since when the device has been disconnected (no
        # connection yet, or a connection that was lost); None while
        # connected.
        self._lost_since: Optional[float] = time.monotonic()
        # Closing of a connection dropped by mark_disconnected(), awaited by
        # disconnect().
        self._closing: Optional[asyncio.Task] = None

    def lost_for(self) -> float:
        """Seconds since the connection was lost (or since this manager was
        created, before a first connection); 0 while connected."""
        if self.is_connected or self._lost_since is None:
            return 0.0
        return time.monotonic() - self._lost_since

    @property
    def is_connected(self) -> bool:
        """Whether a connection is open. A connected device stops
        advertising, so callers use this to avoid treating a missing
        advertisement as a problem."""
        return self._device is not None and self._device.is_connected

    async def _resolve_current_ble_device(self):
        """The BLEDevice currently advertising self.serial, or None."""
        return await _resolve_connectable_ble_device(self.hass, self.serial)

    def _raise_if_retired(self) -> None:
        if self.retired:
            raise GatewayReplaced(f"{self.serial} is no longer the gateway -- not reconnecting it")

    def mark_disconnected(self) -> None:
        """Forces the next ensure_connected() to reconnect, for when a read
        failed while the client may still report being connected.

        The dropped connection is closed in the background: left open, it
        would keep holding one of the adapter's connection slots, and the
        device, still connected, wouldn't advertise, so the reconnect
        couldn't find it."""
        device = self._device
        if device is not None and self._lost_since is None:
            self._lost_since = time.monotonic()
        self._device = None
        if device is not None:
            # Not a background task: Home Assistant cancels those when it
            # stops, which would leave the connection open.
            self._closing = self.hass.async_create_task(
                self._async_close(device), f"mobius close dropped connection to {self.serial}",
            )

    async def _async_close(self, device: MobiusDevice) -> None:
        try:
            await device.disconnect()
        except Exception as err:
            _LOGGER.debug("Closing the dropped connection to %s raised (ignored): %s", self.serial, err)

    async def ensure_connected(self, acquire_semaphore: bool = True) -> MobiusDevice:
        """Returns the connected MobiusDevice, reconnecting first (address
        resolved from the serial via Home Assistant's Bluetooth cache) if
        needed. acquire_semaphore=False: the caller already holds the
        shared connection semaphore."""
        if self.is_connected:
            return self._device
        if self._lost_since is None:
            self._lost_since = time.monotonic()
        self._raise_if_retired()

        async with self._lock:
            # Another coordinator may have reconnected while we waited.
            if self.is_connected:
                return self._device
            self._raise_if_retired()

            _LOGGER.debug("%s needs a fresh connection -- resolving its current address", self.serial)
            ble_device = await self._resolve_current_ble_device()
            if ble_device is None:
                raise DeviceNotAdvertising(
                    f"No device currently advertising serial {self.serial!r} was "
                    "found in Home Assistant's Bluetooth cache"
                )

            semaphore_wait_start = time.monotonic()
            async with (self._semaphore if acquire_semaphore else contextlib.nullcontext()):
                semaphore_wait_seconds = time.monotonic() - semaphore_wait_start
                if semaphore_wait_seconds > 1.0:
                    _LOGGER.debug(
                        "%s waited %.1fs for a free connection slot "
                        "(MAX_CONCURRENT_CONNECTIONS reached)",
                        self.serial, semaphore_wait_seconds,
                    )
                self._raise_if_retired()
                connect_start = time.monotonic()
                try:
                    new_device = await _connect(ble_device, self.serial)
                except Exception as err:
                    _LOGGER.debug(
                        "%s connection attempt failed after %.1fs: %s",
                        self.serial, time.monotonic() - connect_start, err,
                    )
                    raise UpdateFailed(
                        f"Error connecting to {self.serial}: {err}"
                    ) from err
                if self.retired:
                    # Retired while connecting: whoever retired it has
                    # already disconnected, so nothing else would close this.
                    await self._async_close(new_device)
                    self._raise_if_retired()
                _LOGGER.debug(
                    "%s connected in %.1fs", self.serial, time.monotonic() - connect_start,
                )

            self._device = new_device
            self._lost_since = None
            return self._device

    async def close(self) -> None:
        """Disconnects for good, when Home Assistant stops. A connection
        attempt in progress is waited for, and closes what it opened."""
        self.retired = True
        async with self._lock:
            await self.disconnect()

    async def disconnect(self) -> None:
        if self._device is not None:
            _LOGGER.debug("Disconnecting %s", self.serial)
            try:
                await self._device.disconnect()
            except Exception as err:
                _LOGGER.debug("Disconnecting %s raised (ignored, tearing down anyway): %s", self.serial, err)
            self._device = None
            if self._lost_since is None:
                self._lost_since = time.monotonic()
        # A connection dropped by mark_disconnected() is closed before this
        # returns, so a caller releasing the connection semaphore next (a
        # Bluetooth-only poll) really frees the slot.
        closing, self._closing = self._closing, None
        if closing is not None:
            # wait(), not await: a cancelled close must not end the caller.
            await asyncio.wait([closing])


def _supports(supported_attribute_ids: Optional[set], attr_id: int) -> bool:
    """Whether `attr_id` is supported; True when support is unknown."""
    return supported_attribute_ids is None or attr_id in supported_attribute_ids


def derive_hw_version(hardware_info: dict) -> Optional[str]:
    """The HardwareInfo "Revision" value (an int) as a string."""
    raw = hardware_info.get("Revision")
    return None if raw is None else str(raw)


def device_display_name(serial: str, data: dict) -> Optional[str]:
    """The device's own name, else "{model} ({serial})", else None."""
    model = data.get("model")
    return data.get("name") or (f"{model} ({serial})" if model else None)


def used_scenes(data: dict) -> list:
    """The configured scenes in coordinator data, without empty slots."""
    return [s for s in data.get("configured_scenes") or [] if not s.is_empty]


def container_is_monitored(dose: dict | None) -> bool:
    """False when the pump reports it doesn't track its container level
    (ContainerMonitor NoMonitor): the remaining volume then means nothing.
    An unknown monitor type counts as monitored."""
    return bool(dose) and dose.get("container_monitor") != "none"


# Dose enum members shown as "none". Keyed by (enum type, member name), not
# by member: they are IntEnums, so NoMonitor, NoSensor and
# DoseHaltState.Running (all 0) would be the same dict key.
_ENUM_NONE_MEMBERS = {
    ("ContainerMonitorType", "NoMonitor"),
    ("DoseSensorType", "NoSensor"),
}


def _enum_key(value) -> Optional[str]:
    """A dose enum as the state the sensors show: its name in lower case,
    "none" for NoSensor / NoMonitor. The states are the ENUM sensors'
    options (sensor.py)."""
    if value is None:
        return None
    if (type(value).__name__, value.name) in _ENUM_NONE_MEMBERS:
        return "none"
    return value.name.lower()


def _dose_info_dict(dose) -> Optional[dict[str, Any]]:
    """coordinator.data["dose"] from python-mobius DoseInfo."""
    if dose is None:
        return None
    return {
        "container_volume_ul": dose.container_volume_ul,
        "container_current_volume_ul": dose.container_current_volume_ul,
        "dispensed_today_ul": dose.dispensed_today_ul,
        "daily_target_ul": dose.daily_target_ul,
        "expected_so_far_ul": dose.expected_so_far_ul,
        "container_monitor": _enum_key(dose.container_monitor),
        "dose_sensor_type": _enum_key(dose.sensor_type),
        "halt_state": _enum_key(dose.halt_state),
    }


class EmptyRelayedPoll(Exception):
    """A relayed poll returned no data at all."""


def _is_empty(full_poll) -> bool:
    """Whether a poll read nothing. The model and serial only count when this
    poll read them: otherwise they come from the static cache, and only the
    attributes read by every poll tell."""
    info = full_poll.device_info
    if full_poll.static_read and (info.get("model_raw") is not None or info.get("serial") is not None):
        return False
    return (
        info.get("error_state") is None
        and full_poll.metadata.epoch is None and full_poll.metadata.local_time is None
    )


async def _fetch_all(
    device, cached_supported_attribute_ids=None, batch_disabled=False,
    cached_primitive_type=None, cached_model=None, group: Optional[PanGroup] = None,
    configuration_cache: Optional[ConfigurationCache] = None, relayed: bool = False,
) -> tuple[dict[str, Any], set[int], bool, Optional[PrimitiveType], Optional[Model]]:
    """
    One poll (get_full_poll_batch()). `device` is a MobiusDevice or a
    RelayedMobiusDevice.

    Returns (info, supported_attribute_ids, used_batch, primitive, model).
    Only `info` becomes coordinator.data; the rest is state the coordinator
    keeps between polls and must not appear in diagnostics.

    cached_supported_attribute_ids: the supported attribute set from an
      earlier poll (None to read it). It changes only with a firmware
      update, which the full poll reports (attribute_table_changed); the
      set is then read again on the next poll.
    batch_disabled: passed as force_individual_reads once batching has
      failed BATCH_FAILURE_THRESHOLD times.
    cached_primitive_type / cached_model: from an earlier poll (neither
      changes for a device); None on the first poll, which reads them.
    group: the device's PanGroup, used to resolve a pump's Master parameter
      to a serial. Optional.
    configuration_cache: the device's ConfigurationCache: with it, the
      scenes and the schedule are read only when their checksum changed
      (light intensities are still computed every poll, from the cached
      schedule), and the rarely-changing attributes every
      STATIC_REFRESH_INTERVAL. Optional.
    relayed: the poll goes through a gateway; raises EmptyRelayedPoll when
      nothing could be read.
    """
    now = dt_util.now()
    minute_of_day = now.hour * 60 + now.minute

    if cached_supported_attribute_ids is not None:
        supported_attribute_ids = supported_attribute_ids_to_cache = cached_supported_attribute_ids
    else:
        try:
            supported = await device.get_supported_attributes()
            supported_attribute_ids = supported_attribute_ids_to_cache = {s.attr_id for s in supported}
        except Exception as e:
            _LOGGER.warning(
                "get_supported_attributes() failed this poll (%s) -- reading every attribute "
                "individually this poll; reading the list again next poll", e,
            )
            # None: unknown, every attribute is tried one at a time.
            supported_attribute_ids = supported_attribute_ids_to_cache = None

    # The device's Epoch is read by the poll's first request: Home
    # Assistant's clock is taken right before it, and the poll's duration
    # bounds the error (see clock_drift below).
    poll_started_at = time.time()
    poll_started = time.monotonic()
    full_poll = await device.get_full_poll_batch(
        primitive=cached_primitive_type, model=cached_model, which=1, minute_of_day=minute_of_day, now=now,
        supported_attribute_ids=supported_attribute_ids, force_individual_reads=batch_disabled,
        cache=configuration_cache,
    )
    poll_seconds = time.monotonic() - poll_started
    if relayed and _is_empty(full_poll):
        if configuration_cache is not None:
            # An empty reply to a static read was cached as well.
            configuration_cache.invalidate_static()
        raise EmptyRelayedPoll(f"no attribute of {device.serial} could be read")
    primitive, model = full_poll.primitive, full_poll.model
    used_batch = full_poll.used_batch
    if configuration_cache is not None and full_poll.configuration_read:
        _LOGGER.debug(
            "%s: read %s this poll (not cached, or its checksum changed)",
            full_poll.device_info.get("serial"), ", ".join(full_poll.configuration_read),
        )
    if full_poll.attribute_table_changed:
        _LOGGER.info(
            "%s: supported attribute table changed (firmware update?) -- reading it again "
            "on the next poll", full_poll.device_info.get("serial"),
        )
        supported_attribute_ids_to_cache = None
    info = dict(full_poll.device_info)
    info["temperatures"] = {sensor.name: value for sensor, value in full_poll.temperatures.items()}
    metadata = full_poll.metadata
    light_poll = full_poll.light_poll

    info["support"] = support_tier(primitive)
    if primitive in PUMP_PRIMITIVES:
        info["telemetry"] = full_poll.pump_telemetry
        if info["telemetry"].get("gph") is not None and not info["telemetry"].get("gph_reliable"):
            _LOGGER.debug(
                "%s: gph reading (%s) is not considered reliable for this "
                "device (model=%s, primitive=%s) -- see get_pump_telemetry()'s "
                "own docstring in python-mobius for why; the flow sensor "
                "won't be created for this reason if it's missing",
                info.get("serial"), info["telemetry"]["gph"], model, primitive,
            )
        operation_state = full_poll.operation_state
        info["operation_state"] = operation_state.name if operation_state is not None else None
        # "BatteryBackup" while the pump runs on battery.
        info["operation_mode"] = info["telemetry"].get("operation_mode")
        # None when the pump doesn't support the setting.
        info["battery_backup"] = asdict(full_poll.battery_backup) if full_poll.battery_backup else None
        info["boosted_battery"] = asdict(full_poll.boosted_battery) if full_poll.boosted_battery else None
        # Vectra closed-loop mode (see VectraInfo); None for other pumps.
        info["closed_loop"] = full_poll.vectra_info.closed_loop if full_poll.vectra_info else None
    elif info["support"] == "dose":
        if full_poll.dose is None:
            # The dose parser exists; this pump just reports nothing for it.
            info["support_note"] = (
                "Dosing pump that doesn't report its container level (ContainerCurrentVolume, 2313), "
                "so no dose data is available."
            )
    elif primitive not in LIGHT_PRIMITIVES:
        size = PRIMITIVE_SIZE.get(primitive) if primitive else None
        info["support_note"] = (
            f"PrimitiveType {info.get('primitive_type')!r} has no parser implemented"
            + (f" ({size} byte primitive)." if size is not None else ".")
        )

    # Dosing pumps: container level and schedule targets (python-mobius
    # DoseInfo); None for every other device.
    info["dose"] = _dose_info_dict(full_poll.dose)

    # Device clock versus Home Assistant's (seconds; positive = device
    # behind) and its time zone, for _async_check_tank_time() in __init__.py.
    # None when the poll took longer than CLOCK_DRIFT_MAX_POLL_SECONDS: the
    # Epoch may have been read anywhere in that time, so the drift can't be
    # told from the threshold (a slow relayed poll looked like a device
    # clock running ahead).
    info["clock_drift"] = (
        int(poll_started_at) - metadata.epoch
        if metadata.epoch is not None and poll_seconds <= CLOCK_DRIFT_MAX_POLL_SECONDS else None
    )
    info["olson_tz"] = metadata.olson_tz
    info["firmware_versions"] = metadata.firmware_versions
    info["sw_version"] = metadata.firmware_version
    info["hardware_info"] = metadata.hardware_info
    # The firmware parts the Mobius cloud is asked about (update.py).
    info["firmware_images"] = [
        {"label": firmware_label(image.firmware_type, model), "image_id": int(image.image_id),
         "version": image.version}
        for image in metadata.firmware_images
    ]

    if primitive in LIGHT_PRIMITIVES:
        info["channels"] = [c.name for c in metadata.supported_channels]
        info["schedule_point_count"] = len(light_poll.schedule_points)
        current = light_poll.intensities
        # The colour channels as the light reports them, which covers scenes;
        # the computed value where it reports none (and for Brightness).
        info["current_intensities"] = {
            ch.name: v for ch, v in {**current, **light_poll.output_intensities}.items()
        }
        # Which lunar/schedule branch produced the intensities.
        _LOGGER.debug("%s light intensity diagnostics: %s", device.serial, current.diagnostics)
        # The schedule-level dimmer setting (0.0-1.0). Not
        # diagnostics["scalar"], which during the night segment is the lunar
        # reduction.
        info["schedule_intensity"] = light_poll.schedule_intensity
        # LunarPhasesEnabled (the app's "Lunar" chip) and the current moon
        # phase, valid at any time of day (diagnostics["lunar_enabled"] is
        # only set during the night segment). All None when the light
        # doesn't support the attribute; the lunar switch and the card's moon
        # toggle are only offered when it does.
        lunar_supported = _supports(supported_attribute_ids, C2Attribute.LunarPhasesEnabled)
        info["lunar_supported"] = lunar_supported
        info["lunar_enabled"] = light_poll.lunar_enabled if lunar_supported else None
        info["lunar_phase_day"] = light_poll.lunar_phase_day if lunar_supported else None
        info["moon_phase_icon"] = moon_phase_icon(light_poll.lunar_phase_day) if lunar_supported else None
        info["moon_phase_name"] = moon_phase_name(light_poll.lunar_phase_day) if lunar_supported else None
        # Calibration is a light feature.
        info["calibration"] = metadata.calibration

    elif primitive in PUMP_PRIMITIVES:
        info["schedule_point_count"] = len(full_poll.pump_schedule_points)
        block = get_active_pump_block(full_poll.pump_schedule_points, minute_of_day)
        if block:
            info["current_pump_mode"] = block.pump.mode.name
            info["current_pump_params"] = params_with_parent_serial(pump_params_to_dict(block.pump.params), group)

    # Supported per attribute, on any device type; None when none of the
    # four attributes is supported.
    info["advanced_features"] = asdict(metadata.advanced_features) if metadata.advanced_features else None

    info["configured_scenes"] = full_poll.configured_scenes
    info["current_scene"] = current_scene = full_poll.current_scene
    # When the running scene ends, so the remaining time can count down
    # between polls.
    info["current_scene_ends_at"] = (
        (dt_util.utcnow() + timedelta(seconds=current_scene.duration_seconds)).isoformat()
        if current_scene is not None else None
    )

    return info, supported_attribute_ids_to_cache, used_batch, primitive, model


class MobiusDeviceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """One coordinator per device. See the module docstring."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, registry: GatewayRegistry,
        serial: str, pan_id: int, bluetooth_only: bool = False,
    ):
        super().__init__(hass, _LOGGER, name=f"mobius_{serial}", update_interval=POLL_INTERVAL)
        self.config_entry = entry
        self.registry = registry
        self.serial = serial
        self.pan_id = pan_id
        # A Bluetooth-only device (not on the tank's Thread mesh) is not a
        # member of the registry's group: it is polled over a connection of
        # its own, opened for each poll, and is never a gateway or relay
        # target.
        self.bluetooth_only = False
        self.direct_connection: Optional[MobiusConnectionManager] = None
        if bluetooth_only:
            self._become_bluetooth_only()
        self._last_success: Optional[Any] = None
        # False while self.data is the last good data kept through failed
        # polls (MARK_UNAVAILABLE_AFTER): still shown, but not acted on
        # (__init__.py's clock check).
        self.data_is_current = False
        # Supported attribute ids, read once and again after the device's
        # attribute table changes (see _fetch_all()).
        self._supported_attribute_ids: Optional[set[int]] = None
        # The firmware version the table belongs to, which stands in for the
        # checksum of a device without SupportedAttributesCRC.
        self._attribute_table_firmware: Optional[str] = None
        # Scenes and schedule with their checksums, and the attributes that
        # rarely change, kept between polls.
        self.configuration_cache = ConfigurationCache(
            static_refresh_interval=STATIC_REFRESH_INTERVAL.total_seconds(),
        )
        # Batch failure tracking (see _record_batch_result()). Reset when the
        # group's gateway changes, since batch failures can be specific to
        # one relay path.
        self._consecutive_batch_failures = 0
        self._batch_disabled = False
        # PanGroup.generation seen by the previous fetch; None before the
        # first one.
        self._last_seen_gateway_generation: Optional[int] = None
        # A failed poll was followed by a small read that answered (see
        # _answers_small_read()); logged once per streak of such polls.
        self._reachable_but_poll_failing = False
        # Consecutive such polls that another gateway may fix (see
        # _record_reachable_poll_failure()).
        self._unpollable_polls = 0
        # Powered off or gone: not polled until seen again (see
        # _is_absent()).
        self.absent = False
        # Read on the first successful poll; neither changes for a device.
        self._primitive_type: Optional[PrimitiveType] = None
        self._model: Optional[Model] = None

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self._fetch()
            self._last_success = dt_util.utcnow()
            self.data_is_current = True
            self._sync_device_registry_info(data)
            return data
        except Exception as err:
            now = dt_util.utcnow()
            self.data_is_current = False
            if self._last_success is not None and (now - self._last_success) < MARK_UNAVAILABLE_AFTER:
                _LOGGER.debug(
                    "Read failed for %s (%s), within the %s grace period -- "
                    "keeping last-known-good data instead of going unavailable",
                    self.serial, err, MARK_UNAVAILABLE_AFTER,
                )
                return self.data
            raise UpdateFailed(f"Error communicating with {self.serial}: {err}") from err

    def _sync_device_registry_info(self, data: dict[str, Any]) -> None:
        """
        Updates the device registry's sw_version, hw_version, name, model
        and manufacturer after every successful read, so firmware updates
        and a placeholder name set before the first read are corrected.
        A user-set name is stored in name_by_user and is not affected.

        The device is looked up by serial, like sensor.py's _device_info()
        builds its identifiers.
        """
        sw_version = data.get("sw_version")
        hw_version = derive_hw_version(data.get("hardware_info") or {})
        model = data.get("model")
        manufacturer = data.get("manufacturer")
        name = device_display_name(self.serial, data)
        if not any([sw_version, hw_version, model, manufacturer, name]):
            return
        device_registry = dr.async_get(self.hass)
        device_entry = device_registry.async_get_device_by_identifier(
            (DOMAIN, self.serial), self.config_entry.entry_id,
        )
        if device_entry is None:
            return
        wanted = {
            "sw_version": sw_version, "hw_version": hw_version, "model": model,
            "manufacturer": manufacturer, "name": name,
        }
        updates = {k: v for k, v in wanted.items() if v and getattr(device_entry, k) != v}
        if updates:
            device_registry.async_update_device(device_entry.id, **updates)

    async def async_get_connected_device(self) -> "MobiusDevice":
        """
        A connected MobiusDevice for this device: the gateway connection if
        this device is the gateway, else a RelayedMobiusDevice through it.
        For one-off actions (buttons, services); unlike _fetch(), failures
        are not recorded against the gateway.

        A Bluetooth-only device returns its own connection, which stays
        open until its next poll closes it.

        Raises HomeAssistantError if the group has no gateway.
        """
        if self.bluetooth_only:
            return await self.direct_connection.ensure_connected()
        group = self.registry.group(self.pan_id)
        if group is None or group.gateway_serial is None:
            raise HomeAssistantError(
                f"No gateway currently available for pan_id {self.pan_id:#06x}"
            )
        gateway_device = await group.gateway_connection.ensure_connected()
        if group.gateway_serial == self.serial:
            return gateway_device
        peer = await self._resolve_own_mesh_peer(group)
        return RelayedMobiusDevice(gateway_device, peer)

    def _record_batch_result(self, used_batch: bool) -> None:
        """
        Counts consecutive polls whose batched read fell back to individual
        reads, and disables batching after BATCH_FAILURE_THRESHOLD of them.
        Once disabled nothing is counted: every poll then reports
        used_batch=False by design.
        """
        if self._batch_disabled:
            return
        _LOGGER.debug("%s: metadata fetch used_batch=%s", self.serial, used_batch)
        if used_batch:
            if self._consecutive_batch_failures > 0:
                _LOGGER.debug(
                    "%s: batched metadata read succeeded again after %d consecutive "
                    "failure(s) -- resetting the counter",
                    self.serial, self._consecutive_batch_failures,
                )
            self._consecutive_batch_failures = 0
            return

        self._consecutive_batch_failures += 1
        _LOGGER.debug(
            "%s: batched metadata read failed this poll (the individual-reads "
            "fallback was used instead, successfully) -- %d/%d consecutive",
            self.serial, self._consecutive_batch_failures, BATCH_FAILURE_THRESHOLD,
        )
        if self._consecutive_batch_failures >= BATCH_FAILURE_THRESHOLD:
            self._batch_disabled = True
            _LOGGER.debug(
                "%s: disabling batched metadata reads after %d consecutive failures -- "
                "using individual reads for every future poll on this device instead",
                self.serial, self._consecutive_batch_failures,
            )

    @property
    def supported_attribute_names(self) -> Optional[list[str]]:
        """
        The supported attributes as sorted C2Attribute names
        ("unknown(<id>)" for ids the enum doesn't know), for display as an
        entity attribute. None until the first successful poll.
        """
        if self._supported_attribute_ids is None:
            return None
        names = []
        for attr_id in sorted(self._supported_attribute_ids):
            attr = enum_or_none(C2Attribute, attr_id)
            names.append(attr.name if attr is not None else f"unknown({attr_id})")
        return names

    def forget_cached_data(self) -> None:
        """Makes the next poll read everything again: the scenes and
        schedule, and the attributes that rarely change (the tank's
        "Refresh all data" button).

        The supported attribute table is kept when its checksum or firmware
        version is known: reading it again can fail through the current
        gateway, which would take a working device down, and a changed table
        is noticed anyway."""
        crc = self.configuration_cache.supported_attributes_crc
        if crc is None and self._attribute_table_firmware is None:
            self._supported_attribute_ids = None
        self.configuration_cache.clear()
        self.configuration_cache.supported_attributes_crc = crc

    async def _load_attribute_table(self) -> None:
        """Takes the supported attribute table kept from before a restart,
        with its checksum or firmware version, so the poll notices when it
        has changed since."""
        if self._supported_attribute_ids is not None:
            return
        self._supported_attribute_ids, crc, self._attribute_table_firmware = await attribute_store.async_get(
            self.hass, self.serial,
        )
        if self._supported_attribute_ids is not None:
            self.configuration_cache.supported_attributes_crc = crc

    async def _store_attribute_table(self, firmware: Optional[str]) -> None:
        """Keeps the table after a successful poll, or drops the kept one
        when it changed: the poll found another checksum or, on a device
        without one, another `firmware` version (None: not read). With
        neither known the table is not kept: nothing would notice when it
        changes."""
        crc = self.configuration_cache.supported_attributes_crc
        if crc is None and firmware is not None:
            if self._attribute_table_firmware not in (None, firmware):
                _LOGGER.info(
                    "%s: firmware changed from %s to %s -- reading the supported attribute "
                    "table again on the next poll", self.serial, self._attribute_table_firmware, firmware,
                )
                self._supported_attribute_ids = None
            self._attribute_table_firmware = firmware
        if self._supported_attribute_ids is not None and crc is None and self._attribute_table_firmware is None:
            return
        await attribute_store.async_set(
            self.hass, self.serial, self._supported_attribute_ids, crc, self._attribute_table_firmware,
        )

    async def _record_reachable_poll_failure(self, expected_generation: int) -> None:
        """A relayed poll failed although the device answers small reads.

        A batched read that times out also fails the individual reads after
        it, so it is counted here to get batching disabled. When that
        doesn't help, or the supported attribute table can't be read at all,
        this gateway's route to the device is the likely problem: after
        UNPOLLABLE_VIA_GATEWAY_POLLS such polls the registry may choose
        another gateway."""
        if self._supported_attribute_ids is not None and not self._batch_disabled:
            self._record_batch_result(False)
            return
        self._unpollable_polls += 1
        if self._unpollable_polls >= UNPOLLABLE_VIA_GATEWAY_POLLS:
            self._unpollable_polls = 0
            await self.registry.record_unpollable_via_gateway(self.pan_id, self.serial, expected_generation)

    def _become_bluetooth_only(self) -> None:
        """Switches this coordinator to its own connection (see
        self.bluetooth_only). Leaving the registry's group is up to the
        caller (async, see _check_bluetooth_only())."""
        self.bluetooth_only = True
        if self.direct_connection is None:
            self.direct_connection = MobiusConnectionManager(self.hass, self.serial, self.registry.semaphore)

    async def _check_bluetooth_only(self) -> None:
        """
        Switches a device set up as a mesh member to Bluetooth-only once its
        model says so: from its advertisement, or from its model read by a
        poll (e.g. when it was the gateway). Setup normally decides this
        already; this covers a device that wasn't advertising then.
        """
        if self.bluetooth_only or (self._model is not None and not is_bluetooth_only(self._model)):
            return
        detected = is_bluetooth_only(self._model) or bool(advertised_as_bluetooth_only(self.hass, self.serial))
        if not detected:
            return
        _LOGGER.info(
            "%s is a Bluetooth-only device (not on the tank's Thread mesh) -- polling it over its "
            "own connection from now on", self.serial,
        )
        self._become_bluetooth_only()
        group = self.registry.group(self.pan_id)
        if group is not None and self.serial in group.members:
            await self.registry.leave(self.pan_id, self.serial)

    async def _fetch_direct(self) -> dict[str, Any]:
        """
        _fetch() of a Bluetooth-only device: connects, polls and disconnects
        while holding the shared connection semaphore, so polls of several
        Bluetooth-only devices never hold connections at the same time. A
        connection opened by an action in between (async_get_connected_device())
        is reused and closed here.
        """
        async with self.registry.semaphore:
            try:
                return await self._fetch_direct_connected()
            finally:
                await self.direct_connection.disconnect()

    async def _fetch_direct_connected(self) -> dict[str, Any]:
        _LOGGER.debug("%s polling as Bluetooth-only (direct)", self.serial)
        try:
            device = await self.direct_connection.ensure_connected(acquire_semaphore=False)
            await self._load_attribute_table()
            data, self._supported_attribute_ids, used_batch, self._primitive_type, self._model = await _fetch_all(
                device, cached_supported_attribute_ids=self._supported_attribute_ids,
                batch_disabled=self._batch_disabled,
                cached_primitive_type=self._primitive_type, cached_model=self._model,
                group=self.registry.group(self.pan_id),
                configuration_cache=self.configuration_cache,
            )
            self._record_batch_result(used_batch)
            await self._store_attribute_table(data.get("sw_version"))
        except Exception as err:
            _LOGGER.debug("%s poll (Bluetooth-only) failed: %s", self.serial, err)
            self.direct_connection.mark_disconnected()
            raise
        data["mesh_last_seen_at"] = None
        return data

    def _is_absent(self) -> bool:
        """
        Whether this device is absent (powered off or gone):
        - Bluetooth-only: not advertising (ADVERTISEMENT_MAX_AGE) and not
          connected.
        - On the mesh, other than the gateway: missing from the last mesh
          peer list and not advertising (GatewayRegistry.is_absent()).
        The gateway itself is never absent here: a gateway that is gone is
        replaced (see record_gateway_failure(gone=True)).
        """
        if self.bluetooth_only:
            return not self.direct_connection.is_connected and not is_advertising(self.hass, self.serial)
        group = self.registry.group(self.pan_id)
        if group is None or group.gateway_serial == self.serial:
            return False
        return self.registry.is_absent(self.pan_id, self.serial)

    def _set_absent(self, absent: bool, reason: str) -> None:
        if absent == self.absent:
            return
        self.absent = absent
        if absent:
            _LOGGER.info(
                "%s is absent (%s) -- powered off or out of range; not polling it until it's "
                "seen again", self.serial, reason,
            )
            group = self.registry.group(self.pan_id)
            member = group.members.get(self.serial) if group is not None else None
            if member is not None:
                member.consecutive_relay_failures = 0
        else:
            _LOGGER.info("%s is back (%s) -- polling it again", self.serial, reason)

    @callback
    def async_seen_advertising(self) -> None:
        """An advertisement of this device was received: an absent device is
        polled again right away, and the tank's mesh peer list is read at
        its next check."""
        if not self.absent:
            return
        self._set_absent(False, "advertising")
        if not self.bluetooth_only:
            self._request_mesh_peer_read()
        self.hass.async_create_task(self.async_request_refresh())

    def _request_mesh_peer_read(self) -> None:
        """Makes the tank's next check (within TANK_REVALIDATION_INTERVAL)
        read the mesh peer list."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is not None:
            runtime.last_mesh_refresh = None

    async def _fetch(self) -> dict[str, Any]:
        await self._check_bluetooth_only()
        if self._is_absent():
            self._set_absent(True, "not advertising" if self.bluetooth_only else "not on the mesh and not advertising")
            raise DeviceAbsent(f"{self.serial} is absent (powered off or out of range) -- not polling it")
        self._set_absent(False, "present")
        if self.bluetooth_only:
            return await self._fetch_direct()
        group = self.registry.group(self.pan_id)
        if group is None or group.gateway_serial is None:
            raise UpdateFailed(
                f"No gateway currently available for pan_id {self.pan_id:#06x}"
            )

        # One device of a tank polls at a time: a tank's polls take turns
        # on the gateway's connection instead of all starting together
        # (python-mobius already sends one request at a time per
        # connection; this keeps each poll's requests together too).
        async with group.poll_lock:
            return await self._fetch_through_gateway(group)

    async def _fetch_through_gateway(self, group: PanGroup) -> dict[str, Any]:
        """_fetch() of a device on the tank's mesh: through the gateway
        connection, as the gateway or relayed. Called with
        group.poll_lock held."""
        # The gateway may have changed, or gone, while this poll waited.
        if group.gateway_serial is None or group.gateway_connection is None:
            raise UpdateFailed(f"No gateway currently available for pan_id {self.pan_id:#06x}")
        is_gateway = group.gateway_serial == self.serial
        if not is_gateway and not group.gateway_connection.is_connected:
            # Only the gateway's own poll reconnects it: relayed polls
            # reconnecting a gateway that is gone would each wait for the
            # scan and connection timeouts, holding the connection slot.
            raise GatewayDown(
                f"gateway {group.gateway_serial!r} isn't connected -- skipping this poll "
                "(the gateway's own poll reconnects it)"
            )
        # The gateway state this fetch acts on. A read through a torn-down
        # connection only fails at its timeout, possibly after another
        # gateway was promoted; such a failure is not recorded against the
        # new gateway (see PanGroup.generation).
        expected_generation = group.generation
        if self._last_seen_gateway_generation is not None and expected_generation != self._last_seen_gateway_generation:
            if self._batch_disabled or self._consecutive_batch_failures > 0:
                _LOGGER.debug(
                    "%s: gateway generation changed (%d -> %d) -- resetting batch-disabled "
                    "state (was disabled=%s, %d consecutive failure(s)) to give batching a "
                    "fresh chance under the new gateway",
                    self.serial, self._last_seen_gateway_generation, expected_generation,
                    self._batch_disabled, self._consecutive_batch_failures,
                )
            self._batch_disabled = False
            self._consecutive_batch_failures = 0
            self._unpollable_polls = 0
        self._last_seen_gateway_generation = expected_generation
        _LOGGER.debug(
            "%s polling as %s", self.serial, "gateway" if is_gateway else "relayed",
        )
        try:
            device = await self.async_get_connected_device()
            await self._load_attribute_table()
            data, self._supported_attribute_ids, used_batch, self._primitive_type, self._model = await _fetch_all(
                device, cached_supported_attribute_ids=self._supported_attribute_ids,
                batch_disabled=self._batch_disabled,
                cached_primitive_type=self._primitive_type, cached_model=self._model, group=group,
                configuration_cache=self.configuration_cache, relayed=not is_gateway,
            )
            self._record_batch_result(used_batch)
            await self._store_attribute_table(data.get("sw_version"))
            self.registry.update_radio_type(
                self.pan_id, self.serial, (data.get("hardware_info") or {}).get("RadioType"),
            )
            self.registry.update_restart_protected(self.pan_id, self.serial, _restart_protected(data))
            if is_gateway:
                self.registry.record_gateway_success(self.pan_id)
            else:
                self.registry.record_relay_success(self.pan_id, self.serial)

            if is_bluetooth_only(self._model):
                # Read over the gateway connection, i.e. this device was
                # the gateway: switch now (the data itself is fine).
                await self._check_bluetooth_only()
                data["mesh_last_seen_at"] = None
                return data
        except Exception as err:
            _LOGGER.debug(
                "%s poll (%s) failed: %s", self.serial,
                "gateway" if is_gateway else "relayed", err,
            )
            if group.generation != expected_generation:
                # The gateway changed while this fetch was in flight: the
                # failure says nothing about the current gateway, and
                # group.gateway_connection is now a different connection, so
                # neither is touched.
                _LOGGER.debug(
                    "%s's own fetch started under generation %d, but pan_id %#06x is "
                    "now on generation %d -- not recording this failure against the "
                    "current gateway.",
                    self.serial, expected_generation, self.pan_id, group.generation,
                )
            elif is_gateway:
                # The connection may have dropped after ensure_connected()
                # succeeded; force a reconnect on the next poll.
                group.gateway_connection.mark_disconnected()
                gone = (
                    isinstance(err, DeviceNotAdvertising)
                    and group.gateway_connection.lost_for() >= GATEWAY_GONE_AFTER.total_seconds()
                )
                await self.registry.record_gateway_failure(self.pan_id, expected_generation, gone=gone)
            elif isinstance(err, (GatewayReplaced, GatewayDown)) or not group.gateway_connection.is_connected:
                # The gateway connection failed, not the relay to this
                # device: the gateway's own poll deals with that.
                _LOGGER.debug(
                    "%s: not counting this failure -- gateway %r isn't connected", self.serial, group.gateway_serial,
                )
            elif await self._answers_small_read(group):
                # Reachable: the poll failed for another reason (a reply
                # too large to relay, for example), which a restart can't
                # fix, so it isn't counted.
                log = _LOGGER.debug if self._reachable_but_poll_failing else _LOGGER.warning
                log(
                    "%s answers a small read through gateway %r, but its poll failed (%s) -- "
                    "not counting it as unreachable", self.serial, group.gateway_serial, err,
                )
                self._reachable_but_poll_failing = True
                await self._record_reachable_poll_failure(expected_generation)
            elif not self._failure_counts(group):
                _LOGGER.debug(
                    "%s isn't advertising and the mesh peer list is too old to tell whether it's "
                    "still on the mesh -- not counting this failure; reading the peer list at the "
                    "next tank check", self.serial,
                )
                self._request_mesh_peer_read()
            else:
                # May be specific to this target, so the shared connection is
                # left alone; the failure counts towards
                # RELAY_FAILURE_THRESHOLD for this target.
                action = await self.registry.record_relay_failure(self.pan_id, self.serial, expected_generation)
                if action is not None:
                    self.hass.async_create_background_task(
                        async_run_restart(self.hass, self.registry, action),
                        f"mobius automatic restart for pan_id {self.pan_id:#06x}",
                    )
            raise
        self._reachable_but_poll_failing = False
        self._unpollable_polls = 0

        # Written to the registry by the tank check (__init__.py's
        # _async_revalidate_tank(), every MESH_PEER_REFRESH_INTERVAL).
        member = group.members.get(self.serial)
        data["mesh_last_seen_at"] = member.mesh_last_seen_at if member else None
        return data

    def _failure_counts(self, group: PanGroup) -> bool:
        """Whether a relayed device that didn't answer counts as failing (and
        so towards an automatic restart): it is advertising (powered), or a
        mesh peer list read within MESH_LIST_FRESH_FOR_FAILURES lists it (on
        the mesh, only out of Bluetooth range). Otherwise it may be powered
        off, which the next peer list read tells."""
        if is_advertising(self.hass, self.serial):
            return True
        return (
            group.mesh_read_at is not None and group.mesh_serials is not None
            and time.monotonic() - group.mesh_read_at < MESH_LIST_FRESH_FOR_FAILURES.total_seconds()
            and self.serial in group.mesh_serials
        )

    async def _answers_small_read(self, group: PanGroup) -> bool:
        """Whether this relayed device answers a small read (its Model)
        through the gateway, with RELAY_PROBE_TIMEOUT per send."""
        try:
            gateway_device = await group.gateway_connection.ensure_connected()
            peer = await self._resolve_own_mesh_peer(group)
            await RelayedMobiusDevice(gateway_device, peer, timeout=RELAY_PROBE_TIMEOUT).get_attribute(C2Attribute.Model)
            return True
        except Exception as err:
            _LOGGER.debug("%s: small read through gateway %r failed too: %s", self.serial, group.gateway_serial, err)
            return False

    async def _resolve_own_mesh_peer(self, group: PanGroup) -> MeshPeer:
        """A MeshPeer for this device, from the cached mesh address (usually
        discovered at setup by __init__.py) or, failing that, discovered now
        through a brief direct connection."""
        member = group.members.get(self.serial)
        address = member.mesh_address if member else None

        if address is None:
            _LOGGER.debug(
                "%s has no cached mesh address yet -- discovering it on demand "
                "via a brief direct connection", self.serial,
            )
            address = await self._discover_own_mesh_address()
            if address is None:
                raise UpdateFailed(
                    f"Could not determine Thread mesh address for {self.serial} "
                    "(needed to relay through the group's gateway)"
                )
            self.registry.update_mesh_address(self.pan_id, self.serial, address)

        return MeshPeer(serial=self.serial, address=address)

    async def _discover_own_mesh_address(self) -> Optional[bytes]:
        return await discover_mesh_address(self.hass, self.serial, self.registry.semaphore)


async def discover_mesh_address(hass: HomeAssistant, serial: str, semaphore: asyncio.Semaphore) -> Optional[bytes]:
    """The device's own mesh-local address, read through a brief direct
    connection. None if the device can't be reached (callers decide whether
    that is fatal). See _with_temporary_connection() for `semaphore`."""
    return await _with_temporary_connection(
        hass, serial, semaphore, lambda mdevice: mdevice.get_own_mesh_address(),
        "Mesh address discovery",
    )


async def discover_tank_for_serial(
    hass: HomeAssistant, serial: str, semaphore: asyncio.Semaphore,
) -> Optional[Tank]:
    """
    discover_tank() on the device advertising `serial`, through a brief
    direct connection (used by the config flow).

    None means the device couldn't be reached (try again later). A
    reachable device that isn't part of a Thread network returns
    Tank(prefix=None, peers=[]) instead.
    """
    return await _with_temporary_connection(hass, serial, semaphore, discover_tank, "Tank discovery")
