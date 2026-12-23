"""Constants for the Mobius integration."""

import json as _json
from datetime import timedelta
from pathlib import Path as _Path

DOMAIN = "mobius"

# Device serial number. The serial, not the BLE address, identifies a device
# (see python-mobius documentation/12-device-identity-and-address-stability.md);
# CONF_ADDRESS is stored for display only.
CONF_SERIAL = "serial"

# Thread mesh ("tank") id from the BLE advertisement. A device can be moved
# to another tank, so it is re-checked on every reconnect.
CONF_PAN_ID = "pan_id"

# Poll interval for every device (status and schedule in one read).
POLL_INTERVAL = timedelta(seconds=30)

# Connection attempts (gateway connects/reconnects and mesh address
# discovery) allowed in flight at once, across all config entries. Open
# gateway connections don't hold a permit, so with 1 there is at most one new
# attempt on top of the open connections. Bluetooth proxies have a small
# connection limit (3 on ESPHome); with several tanks, each holding a gateway
# connection, that limit can still be reached.
MAX_CONCURRENT_CONNECTIONS = 1

CONNECT_TIMEOUT = 30.0

# Devices sharing a pan_id share one BLE connection (the gateway); the others
# are reached through it. See gateway_registry.py.

# How long a newly forming group waits for other members before choosing the
# gateway by RSSI. An established gateway is only replaced after
# GATEWAY_FAILURE_THRESHOLD failures, not when a better device appears.
GATEWAY_ELECTION_SETTLE_SECONDS = 3.0

# Consecutive failed gateway polls before another member is promoted to
# gateway. Much shorter than MARK_UNAVAILABLE_AFTER because a failing gateway
# takes its whole group down.
GATEWAY_FAILURE_THRESHOLD = 3

# Seconds allowed to close each connection when Home Assistant stops.
SHUTDOWN_DISCONNECT_TIMEOUT = 10

# Consecutive failed relayed reads to one target, through a gateway whose own
# reads succeed, before the target is restarted (see "Automatic restarts" in
# gateway_registry.py), or, with automatic restarts disabled, before another
# gateway is forced. A gateway can lose its mesh route to a single target
# while everything else works. Counted separately from gateway failures so
# the logs show which problem occurred.
RELAY_FAILURE_THRESHOLD = 3

# A relayed poll that fails is followed by a small read of the same device
# (its Model) with this timeout per send. When that answers, the device is
# reachable and the failure is not counted towards RELAY_FAILURE_THRESHOLD:
# a restart can't fix a reply that is too large to relay.
RELAY_PROBE_TIMEOUT = 2.5

# After an automatic restart, failed reads of the restarted devices are not
# counted for this long. A soft reboot takes about 10-20 s; the rest is for
# the device to rejoin the mesh.
RESTART_RECOVERY_WINDOW = timedelta(seconds=60)

# Time without any failed relayed read after which the restart escalation
# starts over from restarting single devices.
RESTART_ESCALATION_RESET_AFTER = timedelta(minutes=10)

# No automatic restart of any kind for this long after a tank restart.
TANK_RESTART_LOCKOUT = timedelta(hours=1)

# Consecutive polls in which the batched metadata read fails while the
# individual-reads fallback succeeds, before batching is disabled for that
# device. Re-enabled when the group's gateway changes, since the failure may
# be specific to the relay path.
BATCH_FAILURE_THRESHOLD = 2

# Consecutive failed polls of a relayed device that still answers a small
# read, with its supported attribute table unread or batching already
# disabled, before it is recorded as not pollable through that gateway. The
# gateway is then replaced by a member known to fail fewer members
# (GatewayRegistry.record_unpollable_via_gateway()).
UNPOLLABLE_VIA_GATEWAY_POLLS = 3

# Time without a successful read before a device's entities become
# unavailable.
MARK_UNAVAILABLE_AFTER = timedelta(minutes=5)

# An advertisement older than this doesn't count as the device currently
# advertising: Home Assistant keeps advertisements of devices that have
# gone away for several minutes. Mobius devices advertise every second or
# so while nobody is connected to them.
ADVERTISEMENT_MAX_AGE = timedelta(seconds=60)

# A gateway that is disconnected and hasn't advertised for this long is
# gone (powered off or out of range): another member is promoted at once
# instead of after GATEWAY_FAILURE_THRESHOLD failed polls.
GATEWAY_GONE_AFTER = timedelta(seconds=20)

# A relayed device whose relay fails while it isn't advertising is only
# counted as failing when the mesh peer list read this recently still
# lists it (it is on the mesh, only out of Bluetooth range). Otherwise the
# peer list is read again first, to tell whether it is absent.
MESH_LIST_FRESH_FOR_FAILURES = timedelta(minutes=2)

# Extra attempts (and delay between them) for a relayed device's first,
# non-blocking refresh at setup. Kept below RELAY_FAILURE_THRESHOLD so setup
# alone can't trigger an automatic restart or a gateway re-election. Missing entities are created
# later anyway (see entity.py's async_add_missing_device_entities()).
SOFT_REFRESH_RETRY_ATTEMPTS = 1  # in addition to the first attempt
SOFT_REFRESH_RETRY_DELAY = 3.0  # seconds

# How often each tank re-checks its mesh membership and member connection
# info (see __init__.py's _async_revalidate_tank()). This is also how devices
# without a known mesh address, or a tank without a gateway, recover. A failed
# check is retried on the next run.
TANK_REVALIDATION_INTERVAL = timedelta(minutes=1)

# How often the tank check reads the mesh peer list through the gateway
# (mesh addresses, each device's last-seen time on the mesh, devices that
# moved between tanks). The other parts of the check run every
# TANK_REVALIDATION_INTERVAL.
MESH_PEER_REFRESH_INTERVAL = timedelta(minutes=5)

# How often each device's rarely-changing attributes (identity, firmware and
# hardware, color channels, calibration, advanced settings, pump flow range
# and battery settings) are read. They are also read on the first poll,
# after Home Assistant writes one of them, after a firmware update, and
# when the tank's "Refresh all data" button is pressed.
STATIC_REFRESH_INTERVAL = timedelta(minutes=10)

# How long a firmware check reply from the Mobius cloud is used before the
# same image and version are checked again (update.py). The cloud asks for
# an hour; firmware is released far less often. A failed check is retried
# after FIRMWARE_RETRY_INTERVAL.
FIRMWARE_CHECK_INTERVAL = timedelta(hours=6)
FIRMWARE_RETRY_INTERVAL = timedelta(hours=1)

# A tank's clock is set when any of its devices drifts more than this many
# seconds from Home Assistant's clock, or reports a different time zone
# (checked after every poll, see __init__.py's _async_check_tank_time()).
# Seconds after a scene is started or cancelled until the tank is read again
# to confirm it (select.py): read at once, the devices may not have applied
# the change yet.
SCENE_RECHECK_DELAY = 10

# How recent a device's last successful poll must be for the schedule card
# to be served the schedule that poll read (checked against the device's
# own checksum) instead of reading it again (websocket_api.py).
SCHEDULE_CACHE_MAX_AGE = timedelta(seconds=60)

CLOCK_DRIFT_THRESHOLD = 60

# A poll taking longer than this gives no clock drift: the device's clock
# may have been read anywhere within it. Well below CLOCK_DRIFT_THRESHOLD.
CLOCK_DRIFT_MAX_POLL_SECONDS = 10.0

# Minimum time between two automatic clock syncs of a tank, so a device that
# doesn't take the time can't cause a write on every poll.
TIME_SYNC_COOLDOWN = timedelta(minutes=5)

# --------------------------------------------------------------------------
# Tank config entries: one per Thread mesh ("tank"), not one per device:
#   {CONF_PAN_ID: 0x1234, CONF_MLPREFIX: "fd1122...", CONF_DEVICES: [
#       {CONF_SERIAL: "765...", CONF_ADDRESS: "AA:BB:..."}, ...
#   ]}
# A device without a tank ("ad-hoc") still uses a one-element CONF_DEVICES.
# --------------------------------------------------------------------------

# List of {CONF_SERIAL, CONF_ADDRESS} dicts.
CONF_DEVICES = "devices"

# The tank's 8-byte mesh-local prefix as hex (see python-mobius
# discover_tank()). Used as the config entry unique_id and the tank device
# identifier (tank_device_identifier()). Absent for ad-hoc entries.
CONF_MLPREFIX = "mlprefix"

# --------------------------------------------------------------------------
# Frontend (Lovelace cards), see frontend/__init__.py.
# --------------------------------------------------------------------------

_MANIFEST_PATH = _Path(__file__).parent / "manifest.json"
with open(_MANIFEST_PATH, encoding="utf-8") as _f:
    INTEGRATION_VERSION: str = _json.load(_f).get("version", "0.0.0")

# URL path the card files are served from.
URL_BASE = "/mobius_frontend"

# One entry per compiled card. The version is appended to the URL so browsers
# reload the cards after an update.
JSMODULES: list[dict[str, str]] = [
    {"name": "Mobius Schedule Card", "filename": "mobius-schedule-card.js", "version": INTEGRATION_VERSION},
    {"name": "Mobius Scene Card", "filename": "mobius-scene-card.js", "version": INTEGRATION_VERSION},
]
