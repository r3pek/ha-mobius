"""
Per-pan_id gateway registry.

Devices with the same pan_id (Thread mesh, "tank") share one BLE
connection. One member of each group is the gateway and owns the connection
(a MobiusConnectionManager); the other members are reached through it with
RelayedMobiusDevice (see coordinator.py). This module tracks group
membership and which member is the gateway.

## Gateway selection

A new group waits GATEWAY_ELECTION_SETTLE_SECONDS for members to join and
then picks the one with the best RSSI, preferring members advertising now
(by their current RSSI) and skipping absent ones (see _best_candidate()
and is_absent()). Members with a K32W radio are only
picked when no other member is available, as the app does when choosing
which device of a tank to connect to. A member's radio type is known after
its first successful poll (update_radio_type()); until then it counts as
not K32W. A member that joins later never
replaces a working gateway; only GATEWAY_FAILURE_THRESHOLD consecutive
gateway failures, a gateway that is gone (disconnected and not advertising
for GATEWAY_GONE_AFTER, replaced at once), the gateway leaving the group,
(with automatic
restarts disabled) RELAY_FAILURE_THRESHOLD failed relays to one target, or
a member that answers small reads but can't be polled through it
(record_unpollable_via_gateway()) change it.

## Failover

A failing gateway is replaced by the best member (as above) that hasn't
failed as gateway in the current round (recently_failed_gateways), among
those known to fail the fewest members as gateway (_badness()), and
becomes a relayed member. Its connection manager is retired, so work
started for it stops reconnecting it, and every member's relay failure
count starts over. When every member has failed once, a new round starts. A
group with no other member is left without a gateway.

## Automatic restarts

A target that fails RELAY_FAILURE_THRESHOLD consecutive relayed reads while
the gateway works is restarted rather than switching gateway, escalating
within an episode:

1. The target alone, the first time it reaches the threshold.
2. Every member currently failing, when a target that was already
   restarted reaches the threshold again.
3. The whole tank (reboot_all() through the gateway), when a target
   reaches the threshold after step 2. No automatic restart follows for
   TANK_RESTART_LOCKOUT.

Restarted devices get RESTART_RECOVERY_WINDOW during which their failed
reads (relayed, or as gateway) are not counted. The episode ends, and the
next failure starts again at step 1, after RESTART_ESCALATION_RESET_AFTER
without a failed relayed read, or when the lockout ends.

record_relay_failure() only decides and returns a RestartAction; the caller
carries it out (coordinator.py's async_run_restart()). The settings are a
RestartPolicy per group, set by the tank's switches (switch.py).

Dosing pumps and return pumps are left out of every step unless the policy
allows them (restart_pumps): a restart can cost a dose, and stops the return
flow. A device whose type isn't known is left out too (see
PanGroup.restart_protected()). reboot_all() reaches every device of the
mesh, also ones that aren't members, so with such a device on it, or before
the mesh peer list has been read, step 3 restarts the other members one by
one instead.

## Moving between tanks

A device's pan_id can change when it is moved to another tank.
__init__.py's periodic tank revalidation detects this and moves the device
between config entries; reloading those entries calls leave() and join().
"""

from __future__ import annotations

import asyncio
import math
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterable, Optional

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from mobius import RADIO_TYPE_LABELS, Model, RadioType, enum_or_none, format_mesh_address

from .const import (
    GATEWAY_ELECTION_SETTLE_SECONDS, GATEWAY_FAILURE_THRESHOLD, RELAY_FAILURE_THRESHOLD,
    RESTART_ESCALATION_RESET_AFTER, RESTART_RECOVERY_WINDOW, SHUTDOWN_DISCONNECT_TIMEOUT, TANK_RESTART_LOCKOUT,
)

if TYPE_CHECKING:
    from .coordinator import MobiusConnectionManager

_LOGGER = logging.getLogger(__name__)


# HardwareInfo "RadioType" label of the radio avoided as gateway.
K32W_RADIO_LABEL = RADIO_TYPE_LABELS[RadioType.K32W]


# Models left out of automatic restarts while only the model is known. A
# Vectra set to closed loop is not a return pump, which its poll tells.
RESTART_PROTECTED_MODELS = frozenset({
    Model.VersaVX1, Model.DoseQD,
    Model.VectraS1, Model.VectraM1, Model.VectraL1, Model.VectraS2, Model.VectraM2, Model.VectraL2,
})


def format_local_until(until: datetime, now: datetime) -> str:
    """`until` for a log line: Home Assistant's local time (as the log's own
    timestamps) and the minutes left, e.g. "09:36:47 (52 min left)"."""
    minutes_left = max(0, math.ceil((until - now).total_seconds() / 60))
    return f"{dt_util.as_local(until).strftime('%H:%M:%S')} ({minutes_left} min left)"


def _log_address(address: Optional[bytes]) -> str:
    return format_mesh_address(address) or "unknown"


@dataclass(frozen=True)
class RestartPolicy:
    """Automatic restart settings of one PanGroup (see "Automatic restarts"
    in the module docstring). enabled=False keeps the gateway switch on
    RELAY_FAILURE_THRESHOLD instead. restart_pumps: whether dosing and
    return pumps may be restarted too."""
    enabled: bool = True
    restart_pumps: bool = False
    recovery_window: timedelta = RESTART_RECOVERY_WINDOW
    escalation_reset_after: timedelta = RESTART_ESCALATION_RESET_AFTER
    tank_restart_lockout: timedelta = TANK_RESTART_LOCKOUT


@dataclass(frozen=True)
class RestartAction:
    """A restart decided by GatewayRegistry.record_relay_failure()."""
    pan_id: int
    # 1: one target, 2: every failing member, 3: the whole tank.
    step: int
    # Members to restart one by one; empty for a step 3 that restarts the
    # whole tank at once.
    serials: tuple[str, ...] = ()

    @property
    def tank(self) -> bool:
        return self.step == 3 and not self.serials


@dataclass
class MemberState:
    """One device's membership in a PanGroup."""
    serial: str
    rssi: Optional[int] = None
    # Mesh-local IPv6 address, needed to relay to this device.
    mesh_address: Optional[bytes] = None
    # When the gateway last heard from this device on the mesh, updated on
    # every gateway poll.
    mesh_last_seen_at: Optional[datetime] = None
    # Consecutive failed relayed reads to this device (see
    # GatewayRegistry.record_relay_failure()).
    consecutive_relay_failures: int = 0
    # HardwareInfo "RadioType" label, from the device's own poll. None
    # until known.
    radio_type: Optional[str] = None
    # End of the recovery window after an automatic restart; failed reads
    # before then are not counted.
    recovering_until: Optional[datetime] = None
    # Whether this is a dosing or return pump, from the device's own poll.
    # None until known (see PanGroup.restart_protected()).
    restart_protected: Optional[bool] = None

    def is_recovering(self, now: datetime) -> bool:
        return self.recovering_until is not None and now < self.recovering_until


@dataclass
class PanGroup:
    """Gateway state of one pan_id."""
    pan_id: int
    gateway_serial: Optional[str] = None
    gateway_connection: Optional["MobiusConnectionManager"] = None
    members: dict[str, MemberState] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Held for each poll of a member over the gateway connection, so the
    # tank's devices are polled one after another (coordinator.py's
    # MobiusDeviceCoordinator._fetch()). Separate from `lock`, which
    # guards the gateway state and is taken while a poll is running.
    poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Consecutive failed reads of the current gateway; reset when the
    # gateway changes.
    consecutive_gateway_failures: int = 0
    # Members that failed as gateway in the current round. Excluded from
    # promotion so every member gets a turn instead of the two best-RSSI
    # members alternating. Only reset once every member has failed (see
    # _promote_away_from_current_gateway()), not on a success.
    recently_failed_gateways: set[str] = field(default_factory=set)
    # Incremented on every gateway assignment. A fetch records the value
    # when it starts; a failure reported under an older generation belongs
    # to a gateway that has already been replaced and is ignored.
    generation: int = 0
    # Per gateway serial, the members that answer small reads but couldn't be
    # polled through it. Mesh routes differ per gateway, so this is kept
    # across gateway changes; a successful poll removes the entry.
    unpollable_via: dict[str, set[str]] = field(default_factory=dict)
    # Members replaced because they failed as gateway themselves. Ranked
    # last until they succeed as gateway (see GatewayRegistry._badness()).
    failed_as_gateway: set[str] = field(default_factory=set)
    restart_policy: RestartPolicy = field(default_factory=RestartPolicy)
    # Restart escalation of the current episode (see "Automatic restarts").
    restarted_individually: set[str] = field(default_factory=set)
    restart_step: int = 0
    last_relay_failure_at: Optional[datetime] = None
    restart_lockout_until: Optional[datetime] = None
    # Serials in the last mesh peer list read successfully through the
    # gateway, and when (time.monotonic()); None before the first read.
    mesh_serials: Optional[set[str]] = None
    mesh_read_at: Optional[float] = None
    # {serial: raw model id} from the same list.
    mesh_models: dict[str, int] = field(default_factory=dict)
    _electing: bool = False
    _gateway_elected: asyncio.Event = field(default_factory=asyncio.Event)

    def member_rssi_items(self, exclude_serials: Optional[set[str]] = None):
        """(serial, rssi) of every member not in `exclude_serials`. K32W
        members are left out when any other member remains."""
        exclude_serials = exclude_serials or set()
        members = [m for serial, m in self.members.items() if serial not in exclude_serials]
        preferred = [m for m in members if m.radio_type != K32W_RADIO_LABEL]
        return [(m.serial, m.rssi) for m in (preferred or members)]

    def restart_protected(self, serial: str) -> bool:
        """Whether `serial` is a dosing or return pump: from its own poll,
        else from its model in the mesh peer list. True when neither is
        known."""
        member = self.members.get(serial)
        if member is not None and member.restart_protected is not None:
            return member.restart_protected
        model = enum_or_none(Model, self.mesh_models.get(serial))
        return model is None or model in RESTART_PROTECTED_MODELS

    def parent_serial_for_master(self, master_hex: str) -> Optional[str]:
        """The member a Sync/EcoSmartBack "Master" parameter (hex of the
        last 8 bytes of the parent pump's mesh address) refers to, or None
        if unknown."""
        suffix = bytes.fromhex(master_hex)
        for serial, member in self.members.items():
            if member.mesh_address is not None and member.mesh_address[-len(suffix):] == suffix:
                return serial
        return None

    def master_for_parent_serial(self, serial: str) -> Optional[str]:
        """The reverse of parent_serial_for_master(): the "Master" hex for
        the pump `serial`, or None if its mesh address isn't known."""
        member = self.members.get(serial)
        if member is None or member.mesh_address is None:
            return None
        return member.mesh_address[-8:].hex()


def params_with_parent_serial(params: dict, group: Optional[PanGroup]) -> dict:
    """Pump parameters ({name: value}, python-mobius pump_params_to_dict())
    with "Master" replaced by "ParentSerial", the serial it refers to (None
    when unknown), so the UI never deals with mesh addresses."""
    result = dict(params)
    if "Master" in result:
        master_hex = result.pop("Master")
        result["ParentSerial"] = group.parent_serial_for_master(master_hex) if group is not None else None
    return result


def params_with_master(params: dict, group: Optional[PanGroup]) -> dict:
    """The reverse of params_with_parent_serial(). Raises ValueError if the
    parent can't be resolved to a mesh address, rather than syncing a pump
    to the wrong device."""
    result = dict(params)
    if "ParentSerial" in result:
        parent_serial = result.pop("ParentSerial")
        master_hex = group.master_for_parent_serial(parent_serial) if group is not None and parent_serial else None
        if master_hex is None:
            raise ValueError(
                f"Can't resolve parent pump {parent_serial!r}'s own mesh address -- "
                f"it may not be part of this tank, or hasn't been reached yet."
            )
        result["Master"] = master_hex
    return result


class GatewayRegistry:
    """One instance per Home Assistant instance (in hass.data), tracking every
    PanGroup. See the module docstring.
    """

    def __init__(
        self, hass: HomeAssistant, semaphore: asyncio.Semaphore,
        election_settle_seconds: float = GATEWAY_ELECTION_SETTLE_SECONDS,
    ):
        self.hass = hass
        self.semaphore = semaphore
        self._election_settle_seconds = election_settle_seconds
        self._groups: dict[int, PanGroup] = {}
        # Kept apart from the groups, which are removed when an entry is
        # reloaded.
        self._restart_policies: dict[int, RestartPolicy] = {}
        self._shut_down = False

    def _group_for(self, pan_id: int) -> PanGroup:
        return self._groups.setdefault(
            pan_id, PanGroup(pan_id=pan_id, restart_policy=self._restart_policies.get(pan_id, RestartPolicy())),
        )

    def update_restart_policy(self, pan_id: int, **changes: Any) -> None:
        """Changes fields of a tank's RestartPolicy, also when it has no group
        yet."""
        policy = replace(self._restart_policies.get(pan_id, RestartPolicy()), **changes)
        self._restart_policies[pan_id] = policy
        group = self._groups.get(pan_id)
        if group is not None:
            group.restart_policy = policy

    def group(self, pan_id: int) -> Optional[PanGroup]:
        """The group for `pan_id`, or None if nobody joined it (or its last
        member left).
        """
        return self._groups.get(pan_id)

    async def join(
        self, pan_id: int, serial: str, rssi: Optional[int] = None,
        prefer_as_gateway: bool = False,
    ) -> PanGroup:
        """Adds `serial` to the group of `pan_id`, creating the group if needed, and
        returns it once it has a gateway (waiting for the election of a new
        group).

        prefer_as_gateway: the caller just connected to this device (e.g. the
        config flow ran discover_tank() on it), so a new group makes it gateway
        right away instead of running the RSSI election. Ignored for a group that
        already has a gateway or an election in progress.
        """
        group = self._group_for(pan_id)
        async with group.lock:
            existing = group.members.get(serial)
            if existing is not None:
                # Keep the existing MemberState (and its cached mesh address) across
                # rejoins, e.g. after a restart.
                existing.rssi = rssi
            else:
                group.members[serial] = MemberState(serial=serial, rssi=rssi)
                _LOGGER.debug(
                    "%s joined pan_id %#06x (rssi=%s, %d member(s) now)",
                    serial, pan_id, rssi, len(group.members),
                )
            if group.gateway_serial is None and not group._electing:
                if prefer_as_gateway:
                    _LOGGER.debug(
                        "%s preferred as gateway for pan_id %#06x -- skipping RSSI election "
                        "(direct connectivity already confirmed)", serial, pan_id,
                    )
                    self._assign_gateway(group, serial)
                    group._gateway_elected.set()
                else:
                    group._electing = True
                    # Tracked by Home Assistant (and cancelled at its
                    # shutdown), unlike a bare ensure_future().
                    self.hass.async_create_background_task(
                        self._elect_initial_gateway(group), f"mobius gateway election for pan_id {pan_id:#06x}",
                    )

        if not group._gateway_elected.is_set():
            await group._gateway_elected.wait()

        return group

    async def _elect_initial_gateway(self, group: PanGroup) -> None:
        try:
            await asyncio.sleep(self._election_settle_seconds)
            async with group.lock:
                if group.gateway_serial is not None:
                    return
                winner = self._best_candidate(group)
                _LOGGER.debug(
                    "Gateway election for pan_id %#06x settled: %r elected from %s",
                    group.pan_id, winner, dict(group.member_rssi_items()),
                )
                self._assign_gateway(group, winner)
        finally:
            # Done (or cancelled): a later join() of a group that has lost
            # its gateway starts a new election. Left set, the tank check
            # could recover a tank's gateway only once.
            group._electing = False
            group._gateway_elected.set()

    def _best_candidate(self, group: PanGroup, exclude_serials: Optional[set[str]] = None) -> Optional[str]:
        """
        The member to make gateway, excluding exclude_serials:

        1. Among members advertising now, the one with the best current
           RSSI. A member that isn't advertising can't be connected to.
        2. Else among members that aren't absent (is_absent()), the best
           RSSI known.
        3. Else among all of them, the same way.

        In each, K32W members are only picked when no other is left (see
        member_rssi_items()).
        """
        # Imported here: coordinator.py imports this module.
        from .coordinator import advertising_rssi

        excluded = exclude_serials or set()
        remaining = [serial for serial in group.members if serial not in excluded]
        live = {serial: advertising_rssi(self.hass, serial) for serial in remaining}
        advertising = {serial for serial, rssi in live.items() if rssi is not None}
        present = {serial for serial in remaining if not self._absent(group, serial, serial in advertising)}

        for tier, use_live_rssi in ((advertising, True), (present, False), (set(remaining), False)):
            if not tier:
                continue
            candidates = group.member_rssi_items(exclude_serials=set(group.members) - tier)
            if use_live_rssi:
                candidates = [(serial, live[serial]) for serial, _stored in candidates]
            with_rssi = [c for c in candidates if c[1] is not None]
            if with_rssi:
                return max(with_rssi, key=lambda c: c[1])[0]
            return candidates[0][0]
        return None

    @staticmethod
    def _absent(group: PanGroup, serial: str, advertising: bool) -> bool:
        """See is_absent()."""
        if advertising or group.mesh_serials is None:
            return False
        if group.gateway_serial == serial and group.gateway_connection is not None and group.gateway_connection.is_connected:
            return False
        return serial not in group.mesh_serials

    def is_absent(self, pan_id: int, serial: str) -> bool:
        """
        Whether `serial` is absent: missing from the last mesh peer list
        read successfully and not advertising (ADVERTISEMENT_MAX_AGE).
        Either alone isn't enough: a device out of Bluetooth range keeps
        working through the mesh, and a peer list can miss a device that
        still advertises. False before the first peer list read.
        """
        from .coordinator import is_advertising

        group = self._groups.get(pan_id)
        if group is None:
            return False
        return self._absent(group, serial, is_advertising(self.hass, serial))

    def update_mesh_peers(
        self, pan_id: int, serials: set[str], read_at: float, models: Optional[dict[str, int]] = None,
    ) -> None:
        """Stores the serials of a mesh peer list read successfully, and
        their raw model ids."""
        group = self._groups.get(pan_id)
        if group is not None:
            group.mesh_serials = set(serials)
            group.mesh_read_at = read_at
            group.mesh_models.update(models or {})

    def _assign_gateway(self, group: PanGroup, serial: Optional[str]) -> None:
        """Makes `serial` the gateway (None clears it), with a new connection
        manager and a reset failure counter, and increments group.generation even
        if the serial didn't change. Must be called with group.lock held.
        """
        # Imported here: coordinator.py imports this module.
        from .coordinator import MobiusConnectionManager

        if group.gateway_connection is not None:
            # Work started for the old gateway stops reconnecting it.
            group.gateway_connection.retired = True
        group.gateway_serial = serial
        group.consecutive_gateway_failures = 0
        group.generation += 1
        # Relay failures counted through the old gateway say nothing about
        # the new route.
        for member in group.members.values():
            member.consecutive_relay_failures = 0
        group.gateway_connection = (
            MobiusConnectionManager(self.hass, serial, self.semaphore)
            if serial is not None else None
        )
        if self._shut_down and group.gateway_connection is not None:
            group.gateway_connection.retired = True

    async def leave(self, pan_id: int, serial: str) -> None:
        """Removes `serial` from its group. If it was the gateway, the best
        remaining candidate becomes gateway (or none if no member is left). An
        empty group is removed.
        """
        group = self._groups.get(pan_id)
        if group is None:
            return
        async with group.lock:
            group.members.pop(serial, None)
            if group.gateway_serial == serial:
                old_connection = group.gateway_connection
                new_gateway = self._best_candidate(group, exclude_serials=group.recently_failed_gateways)
                self._assign_gateway(group, new_gateway)
                if old_connection is not None:
                    await old_connection.disconnect()
                _LOGGER.info(
                    "Gateway for pan_id %#06x (was %r) is leaving; promoted %r",
                    pan_id, serial, new_gateway,
                )
            else:
                _LOGGER.debug(
                    "%s left pan_id %#06x (not the gateway, %d member(s) remain)",
                    serial, pan_id, len(group.members),
                )
            if not group.members:
                self._groups.pop(pan_id, None)

    async def async_shutdown(self, direct_connections: Iterable["MobiusConnectionManager"] = ()) -> None:
        """Closes every gateway connection, and `direct_connections` (those
        of Bluetooth-only devices), when Home Assistant stops.

        Config entries aren't unloaded on shutdown, so without this the
        links are never closed. One can outlive Home Assistant (in BlueZ or
        an ESPHome Bluetooth proxy), and a connected Mobius device doesn't
        advertise, so it can't be found after the restart. No connection is
        opened afterwards."""
        self._shut_down = True
        connections = [g.gateway_connection for g in self._groups.values() if g.gateway_connection is not None]
        connections.extend(direct_connections)

        async def _close(connection: "MobiusConnectionManager") -> None:
            try:
                await asyncio.wait_for(connection.close(), timeout=SHUTDOWN_DISCONNECT_TIMEOUT)
            except Exception as err:  # noqa: BLE001 - best effort on shutdown
                _LOGGER.debug("Closing the connection to %s on shutdown failed: %r", connection.serial, err)
            else:
                _LOGGER.debug("Closed the connection to %s on shutdown", connection.serial)

        # At once, so devices that don't answer don't add up their timeouts.
        await asyncio.gather(*(_close(connection) for connection in connections))

    def record_gateway_success(self, pan_id: int, now: Optional[datetime] = None) -> None:
        """Resets the gateway's consecutive-failure counter.
        recently_failed_gateways is kept (see PanGroup).
        """
        group = self._groups.get(pan_id)
        if group is not None:
            self._maybe_end_restart_episode(group, now or dt_util.utcnow())
            if group.consecutive_gateway_failures > 0:
                _LOGGER.debug(
                    "Gateway %r for pan_id %#06x recovered after %d consecutive failure(s)",
                    group.gateway_serial, pan_id, group.consecutive_gateway_failures,
                )
            group.consecutive_gateway_failures = 0
            group.failed_as_gateway.discard(group.gateway_serial)

    @staticmethod
    def _badness(group: PanGroup, serial: str) -> int:
        """How many members `serial` is known to fail as gateway: all of them
        when it failed as gateway itself, none when it hasn't been tried."""
        if serial in group.failed_as_gateway:
            return len(group.members)
        return len(group.unpollable_via.get(serial, set()) & set(group.members))

    def _best_replacement(self, group: PanGroup, exclude_serials: set[str]) -> Optional[str]:
        """_best_candidate() among the members known to fail the fewest
        members as gateway, so the gateway settles on the one that covers
        the most instead of cycling through all of them."""
        pool = {serial: self._badness(group, serial) for serial in group.members if serial not in exclude_serials}
        if not pool:
            return None
        fewest = min(pool.values())
        worse = {serial for serial, badness in pool.items() if badness > fewest}
        return self._best_candidate(group, exclude_serials=exclude_serials | worse)

    async def record_unpollable_via_gateway(
        self, pan_id: int, target_serial: str, expected_generation: int,
    ) -> bool:
        """Records that `target_serial` answers small reads through the
        current gateway but can't be polled through it. The gateway is
        replaced when some other member is known (or, untried, assumed) to
        fail fewer members. Returns whether it was. `expected_generation` as
        in record_gateway_failure()."""
        group = self._groups.get(pan_id)
        if group is None:
            return False
        async with group.lock:
            current = group.gateway_serial
            if group.generation != expected_generation or current is None or current == target_serial:
                return False
            unpollable = group.unpollable_via.setdefault(current, set())
            unpollable.add(target_serial)
            limit = self._badness(group, current)
            no_better = {serial for serial in group.members if self._badness(group, serial) >= limit} | {current}
            if not set(group.members) - no_better:
                _LOGGER.debug(
                    "No member of pan_id %#06x is known to cover more members than gateway %r -- keeping it",
                    pan_id, current,
                )
                return False
            await self._promote_away_from_current_gateway(
                group, f"can't poll {', '.join(sorted(unpollable))}, which answer(s) small reads",
                avoid=no_better,
            )
            return True

    async def _promote_away_from_current_gateway(
        self, group: PanGroup, reason: str, avoid: Optional[set[str]] = None,
    ) -> Optional[str]:
        """Replaces the current gateway (adding it to recently_failed_gateways) with
        the best candidate that hasn't failed this round, and disconnects the old
        connection. When every member has failed, a new round starts that
        excludes only the gateway that just failed. Members in `avoid` are
        never chosen (it must leave at least one). Must be called with
        group.lock held.
        """
        avoid = avoid or set()
        failing_serial = group.gateway_serial
        old_connection = group.gateway_connection
        if failing_serial is not None:
            group.recently_failed_gateways.add(failing_serial)

        new_gateway = self._best_replacement(group, group.recently_failed_gateways | avoid)
        if new_gateway is None:
            _LOGGER.debug(
                "Every member of pan_id %#06x has now failed since the last success -- "
                "giving everyone a clean slate (excluding only %r, which just failed)",
                group.pan_id, failing_serial,
            )
            group.recently_failed_gateways = {failing_serial} if failing_serial is not None else set()
            new_gateway = self._best_replacement(group, group.recently_failed_gateways | avoid)

        self._assign_gateway(group, new_gateway)
        _LOGGER.warning(
            "Gateway %r for pan_id %#06x %s; promoted %r",
            failing_serial, group.pan_id, reason, new_gateway,
        )
        if old_connection is not None:
            await old_connection.disconnect()
        return new_gateway

    async def record_gateway_failure(
        self, pan_id: int, expected_generation: int, now: Optional[datetime] = None,
        gone: bool = False,
    ) -> bool:
        """Records a failed read of the gateway itself. After
        GATEWAY_FAILURE_THRESHOLD consecutive failures another member is promoted
        and True is returned. gone=True (the gateway has been disconnected and
        not advertising for GATEWAY_GONE_AFTER) promotes another member at
        once.

        expected_generation is the group.generation captured when the failing
        fetch started; if the gateway has changed since, the failure is ignored
        (returns False). A failure during the gateway's restart recovery
        window is ignored too.
        """
        now = now or dt_util.utcnow()
        group = self._groups.get(pan_id)
        if group is None:
            return False
        async with group.lock:
            gateway_member = group.members.get(group.gateway_serial) if group.gateway_serial else None
            if gateway_member is not None and gateway_member.is_recovering(now):
                _LOGGER.debug(
                    "Ignoring gateway failure for pan_id %#06x -- %r is recovering from a restart",
                    pan_id, group.gateway_serial,
                )
                return False
            if group.generation != expected_generation:
                _LOGGER.debug(
                    "Ignoring stale gateway failure for pan_id %#06x -- the group has "
                    "already moved on to generation %d (this failure was from generation "
                    "%d, whatever gateway was current back then)",
                    pan_id, group.generation, expected_generation,
                )
                return False
            group.consecutive_gateway_failures += 1
            if gone:
                await self._promote_away_from_current_gateway(
                    group, "is disconnected and not advertising (powered off or out of range)",
                )
                return True
            if group.consecutive_gateway_failures < GATEWAY_FAILURE_THRESHOLD:
                _LOGGER.debug(
                    "Gateway %r for pan_id %#06x failed (%d/%d consecutive)",
                    group.gateway_serial, pan_id,
                    group.consecutive_gateway_failures, GATEWAY_FAILURE_THRESHOLD,
                )
                return False

            # Not for one that is gone: being powered off says nothing about
            # its routes.
            if group.gateway_serial is not None:
                group.failed_as_gateway.add(group.gateway_serial)
            await self._promote_away_from_current_gateway(
                group, f"failed {GATEWAY_FAILURE_THRESHOLD} consecutive times",
            )
            return True

    async def record_relay_failure(
        self, pan_id: int, target_serial: str, expected_generation: int,
        now: Optional[datetime] = None,
    ) -> Optional[RestartAction]:
        """Records a failed relayed read to `target_serial` through a gateway whose
        own reads succeed. When the target reaches RELAY_FAILURE_THRESHOLD
        consecutive failures, returns the RestartAction to carry out (see
        "Automatic restarts"), or, with the group's restart policy disabled,
        promotes another gateway and resets every member's relay failure
        count. Returns None otherwise. Failures during the target's recovery
        window are not counted. `expected_generation` as in
        record_gateway_failure().
        """
        now = now or dt_util.utcnow()
        group = self._groups.get(pan_id)
        if group is None:
            return None
        async with group.lock:
            if group.generation != expected_generation:
                _LOGGER.debug(
                    "Ignoring stale relay failure (target %s) for pan_id %#06x -- the "
                    "group has already moved on to generation %d (this failure was from "
                    "generation %d, whatever gateway was current back then)",
                    target_serial, pan_id, group.generation, expected_generation,
                )
                return None
            member = group.members.get(target_serial)
            if member is None:
                return None
            if member.is_recovering(now):
                _LOGGER.debug(
                    "Ignoring relay failure to %s for pan_id %#06x -- recovering from a restart",
                    target_serial, pan_id,
                )
                return None
            group.last_relay_failure_at = now
            member.consecutive_relay_failures += 1
            if member.consecutive_relay_failures < RELAY_FAILURE_THRESHOLD:
                _LOGGER.debug(
                    "Relay to %s via gateway %r for pan_id %#06x failed (%d/%d consecutive)",
                    target_serial, group.gateway_serial, pan_id,
                    member.consecutive_relay_failures, RELAY_FAILURE_THRESHOLD,
                )
                return None

            if group.restart_policy.enabled:
                return self._next_restart(group, target_serial, now)

            await self._promote_away_from_current_gateway(
                group, f"failed to relay to {target_serial!r} {RELAY_FAILURE_THRESHOLD} consecutive times",
            )
            for other_member in group.members.values():
                other_member.consecutive_relay_failures = 0
            return None

    def _next_restart(self, group: PanGroup, target_serial: str, now: datetime) -> Optional[RestartAction]:
        """The next escalation step for `target_serial`, which just reached
        RELAY_FAILURE_THRESHOLD, with the group's state updated for it (see
        "Automatic restarts"). None during a tank restart lockout, or when
        every device of the step is protected. Must be called with
        group.lock held.
        """
        policy = group.restart_policy
        if group.restart_lockout_until is not None:
            if now < group.restart_lockout_until:
                group.members[target_serial].consecutive_relay_failures = 0
                _LOGGER.debug(
                    "%s unreachable through gateway %r for pan_id %#06x -- no automatic "
                    "restart until %s (tank restarted recently)",
                    target_serial, group.gateway_serial, group.pan_id,
                    format_local_until(group.restart_lockout_until, now),
                )
                return None
            self._end_restart_episode(group, "the tank restart lockout ended")

        def allowed(serials: Iterable[str]) -> list[str]:
            return [s for s in serials if policy.restart_pumps or not group.restart_protected(s)]

        whole_tank = False
        if target_serial not in group.restarted_individually:
            group.restarted_individually.add(target_serial)
            step, what = 1, "restarting it"
            affected = [target_serial]
        elif group.restart_step < 2:
            step = group.restart_step = 2
            what = "restarting every failing member"
            affected = sorted(
                serial for serial, m in group.members.items()
                if serial != group.gateway_serial
                and m.consecutive_relay_failures > 0 and not m.is_recovering(now)
            )
        else:
            step = group.restart_step = 3
            group.restart_lockout_until = now + policy.tank_restart_lockout
            what = f"restarting the whole tank (no further automatic restart for {policy.tank_restart_lockout})"
            # The gateway last: the others may only be reachable through it.
            affected = sorted(group.members, key=lambda serial: (serial == group.gateway_serial, serial))
            on_mesh = set(affected) | (group.mesh_serials or set())
            # Until the peer list has been read, what else is on the mesh is
            # unknown, so reboot_all() needs the policy to allow every device.
            whole_tank = policy.restart_pumps or (
                group.mesh_serials is not None and len(allowed(on_mesh)) == len(on_mesh)
            )

        restarted = allowed(affected)
        skipped = [serial for serial in affected if serial not in restarted]
        # Also when the target isn't restarted: its next failures escalate.
        group.members[target_serial].consecutive_relay_failures = 0
        for serial in restarted:
            member = group.members[serial]
            member.consecutive_relay_failures = 0
            member.recovering_until = now + policy.recovery_window
        _LOGGER.warning(
            "%s unreachable through gateway %r for pan_id %#06x (%d consecutive failed "
            "polls); %s%s",
            target_serial, group.gateway_serial, group.pan_id, RELAY_FAILURE_THRESHOLD,
            f"{what}: {', '.join(restarted)}" if restarted else "restarting nothing",
            f" (left out as dosing or return pump, or of unknown type: {', '.join(skipped)})" if skipped else "",
        )
        if not restarted:
            return None
        return RestartAction(group.pan_id, step=step, serials=() if whole_tank else tuple(restarted))

    def _end_restart_episode(self, group: PanGroup, reason: str) -> None:
        _LOGGER.info(
            "Automatic restart escalation for pan_id %#06x starts over: %s", group.pan_id, reason,
        )
        group.restarted_individually.clear()
        group.restart_step = 0
        group.restart_lockout_until = None

    def _maybe_end_restart_episode(self, group: PanGroup, now: datetime) -> None:
        """Ends the restart episode once RestartPolicy.escalation_reset_after
        has passed without a failed relayed read (not during a lockout,
        which ends the episode itself)."""
        if not group.restarted_individually and group.restart_step == 0:
            return
        if group.restart_lockout_until is not None and now < group.restart_lockout_until:
            return
        if any(m.consecutive_relay_failures > 0 for m in group.members.values()):
            return
        last_failure = group.last_relay_failure_at
        if last_failure is not None and now - last_failure < group.restart_policy.escalation_reset_after:
            return
        self._end_restart_episode(
            group, f"no failed relayed read for {group.restart_policy.escalation_reset_after}",
        )

    def record_relay_success(self, pan_id: int, target_serial: str, now: Optional[datetime] = None) -> None:
        """Resets the relay failure count of `target_serial`."""
        group = self._groups.get(pan_id)
        if group is not None and target_serial in group.members:
            member = group.members[target_serial]
            if member.consecutive_relay_failures > 0:
                _LOGGER.debug(
                    "Relay to %s via gateway %r for pan_id %#06x recovered after %d "
                    "consecutive failure(s)",
                    target_serial, group.gateway_serial, pan_id, member.consecutive_relay_failures,
                )
            member.consecutive_relay_failures = 0
            group.unpollable_via.get(group.gateway_serial, set()).discard(target_serial)
            self._maybe_end_restart_episode(group, now or dt_util.utcnow())

    def update_restart_protected(self, pan_id: int, serial: str, protected: Optional[bool]) -> None:
        """Stores whether a member is a dosing or return pump. None (not
        read) leaves the stored value. Not locked, like
        update_mesh_address()."""
        group = self._groups.get(pan_id)
        if group is not None and serial in group.members and protected is not None:
            group.members[serial].restart_protected = protected

    def update_mesh_address(self, pan_id: int, serial: str, address: bytes) -> None:
        """Stores a member's mesh-local address. Does nothing for an unknown group
        or member. Not locked: the address isn't used by gateway selection.
        """
        group = self._groups.get(pan_id)
        if group is not None and serial in group.members:
            member = group.members[serial]
            if member.mesh_address != address:
                _LOGGER.debug(
                    "Mesh address for %s (pan_id %#06x): %s -> %s",
                    serial, pan_id,
                    _log_address(member.mesh_address), _log_address(address),
                )
            member.mesh_address = address

    def update_radio_type(self, pan_id: int, serial: str, radio_type: Optional[str]) -> None:
        """Stores a member's HardwareInfo "RadioType" label, used by gateway
        selection from the next election or promotion on. None (unknown)
        leaves the stored value. Not locked, like update_mesh_address().
        """
        group = self._groups.get(pan_id)
        if radio_type is None or group is None or serial not in group.members:
            return
        member = group.members[serial]
        if member.radio_type != radio_type:
            _LOGGER.debug("Radio type for %s (pan_id %#06x): %s", serial, pan_id, radio_type)
        member.radio_type = radio_type

    def update_mesh_last_seen(self, pan_id: int, serial: str, last_seen_at: datetime) -> None:
        """Stores when a member was last heard from on the mesh (see
        coordinator.py's _refresh_mesh_last_seen()). Not locked, like
        update_mesh_address().
        """
        group = self._groups.get(pan_id)
        if group is not None and serial in group.members:
            group.members[serial].mesh_last_seen_at = last_seen_at
