# ha-mobius

A Home Assistant integration for "Mobius" aquarium devices: EcoTech Marine
(VorTech and Vectra pumps, Radion lights), AquaIllumination (Prime, Hydra,
Orbit, Axis), Neptune Systems and NYOS. Built on
[`python-mobius`](https://code.r3pek.org/r3pek/python-mobius), whose
documentation describes the protocol.

Not affiliated with or endorsed by any of these companies.

## Features

- **Automatic discovery** through Home Assistant's Bluetooth integration,
  or manual setup from *Settings → Devices & services → Add integration*.
- **Tanks**: the devices of one tank are added together, under one tank
  device, and share a single Bluetooth connection: one device (the
  gateway) is connected and the others are reached through it. The
  gateway moves to another device automatically when it fails. A device
  that can't be reached through the gateway is restarted automatically,
  escalating to every unreachable device and then the whole tank if
  needed (at most one tank restart per hour). Dosing pumps and return
  pumps are left out unless you allow it, and automatic restarts can be
  turned off per tank. New devices of a configured
  tank are added to it automatically. AI Blades are not on the tank's
  mesh: each is polled over a short connection of its own, one device at
  a time, and tank-wide actions (scenes, restart all, clock) reach them
  too.
- **Lights**: current intensity per channel, schedule intensity, lunar
  phases, calibration status, temperatures.
- **Pumps**: speed, motor power, temperatures, flow (only when the pump reports it reliably),
  operation state and current mode; battery backup settings and whether
  the pump is running on battery.
- **Dosing pumps** (Versa): container level, remaining volume and days
  left, what was dosed today against the dose schedule, container size,
  and a button to mark the container refilled.
- **Scenes**: start a scene on the whole tank or return to the schedule.
- **Settings**: Local control, LED auto-dim, max fan speed and fan
  shutdown, where the device supports them.
- **Dashboard cards** for editing schedules and starting scenes.
- **Maintenance**: reboot buttons, automatic clock and time zone sync, diagnostics
  download.

## Entities

| Entity | Where | |
|---|---|---|
| Channel intensity sensors, Schedule intensity | Lights | |
| Calibration | Lights that report it | Diagnostic |
| Temperatures | Lights and pumps that report them | Diagnostic |
| Lunar phases switch | Lights that support it | |
| Motor speed, Motor power, Estimated flow, Operation state, Current mode | Pumps | Motor power only when reported, estimated flow only when reliable |
| Operating mode (return pump or closed loop) | Vectra | Diagnostic |
| Battery backup speed; Running on battery | Pumps with battery backup | |
| Boosted battery power, on time, off time | Pumps that support them | Only changeable while running on battery |
| Container remaining, Container level, Container days left, Container empty; Refill container button | Dosing pumps | Unavailable when the pump doesn't monitor its container |
| Dosed today, Daily dose (schedule), Expected dosed so far, Dosing halt state | Dosing pumps | |
| Container size (sensor and number) | Dosing pumps | Sensor is diagnostic; setting the size also resets the remaining volume, like the app |
| Container monitoring | Dosing pumps | Diagnostic, disabled by default |
| Local control, Fan shutdown switches; LED auto-dim timeout, Max fan speed selects | Devices that support them | |
| Support tier, Error state, Schedule points, Firmware version, Hardware revision, Mesh address, Configured scenes | Every device | Diagnostic |
| Reboot button | Every device | |
| Firmware update | Devices the Mobius app updates | Checked with the Mobius cloud; install with the app |
| Scene selection | Tank | |
| Restart all devices and Refresh all data buttons, Time sync switch, Poll interval (10-300 s) | Tank | |
| Automatic restarts switch | Tanks with several devices | On by default; when off, the gateway moves instead |
| Automatic restarts of dosing and return pumps switch | Tanks with several devices | Off by default |
| Gateway device, Mesh prefix | Tanks with several devices | Diagnostic |

## Dashboard cards

The cards are installed and registered with the integration (dashboards
in storage mode). Add them from the card picker or in YAML:

```yaml
type: custom:mobius-schedule-card
device_id: <a light or pump device, not the tank>
```

Shows a light's channel history, intensity slider and current moon phase,
or a pump's flow and current mode, and opens a schedule editor: add,
change and delete points, turn lunar phases on or off, load and download
the app's `.mob` files, and save to the device. Lights that share a
schedule group are changed together.

Schedules written from Home Assistant don't reach the Mobius app: it keeps
its own copy and only re-reads a device's schedule when it has none. To
bring the app up to date, download the `.mob` file after saving and import
it in the app (the editor says so too). Editing the schedule in the app
afterwards writes the app's copy back to the device, replacing what Home
Assistant wrote.

```yaml
type: custom:mobius-scene-card
entity: select.<tank>_scene_selection
```

Tiles for the tank's scenes, with the remaining time of the active one.

## Services

| Service | Does |
|---|---|
| `mobius.write_schedule_group` | Writes a schedule to a device and every light in its schedule group |
| `mobius.set_schedule_intensity` | Sets the schedule intensity (0-100 %) of a light and its group |

## Install

### HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=r3pek&repository=ha-mobius&category=integration)

Or in HACS: *Custom repositories* → add
`https://github.com/r3pek/ha-mobius` (type: Integration).

### Manual

Download `mobius.zip` from a release, extract it into
`config/custom_components/mobius/` and restart Home Assistant. Copying the
repository's `custom_components/mobius/` works too, but the cards then
need to be built first (see [`frontend-src/`](./frontend-src/README.md)).

Requires Home Assistant 2026.8.0 or newer. `python-mobius` and
`bleak-retry-connector` are installed automatically.

## Bluetooth proxy hardware

Every Mobius device needs to be within Bluetooth range of *something* Home
Assistant can talk to — either the HA host's own adapter, or an [ESPHome
Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html). A tank
is rarely right next to the server, so a proxy placed near the tank itself
is the practical way to get reliable connections.

Hardware known to work (one option among many):

- [ESP32-S3 DevKitC-1 N16R8 development
  board](https://amzn.to/4gOtYEE): one per tank or area is a good start;
  more give better coverage and more gateway candidates.
- [Waterproof junction box](https://amzn.to/4qtQKF6): reef tanks are
  humid, so house the board in something water-resistant.

(Amazon affiliate links)

An example ESPHome configuration for the ESP32-S3 board as a Bluetooth
proxy is in [`esphome/mobius-bt-proxy.yaml`](./esphome/mobius-bt-proxy.yaml).
The important setting is `bluetooth_proxy: active: true`: the integration
needs real connections to the devices, and active scanning to read their
serial numbers, so a passive-only proxy isn't enough.

## Troubleshooting

- **"No unconfigured Mobius devices found" or "serial number couldn't be
  read"**: the serial number is only received while scanning actively.
  Set at least one Bluetooth adapter or proxy near the tank to the
  "Active" or "Auto" scanning mode.
- **The Mobius app can't connect to a device**: Mobius keeps a Bluetooth
  connection to one device per tank (the gateway), and a connected device
  can't be reached by the app. With several devices the app can use the
  others; with a single-device tank, disable the Mobius entry while you
  use the app (a notification says the same whenever the tank loads).
- **Debug logging**: *Settings → Devices & services → Mobius → Enable
  debug logging* logs connections, gateway changes and mesh scans.
  Automatic restarts are logged as warnings.
- **Diagnostics**: the entry's menu → *Download diagnostics* includes the
  gateway state and whether Home Assistant currently sees each device over
  Bluetooth. Attach it to bug reports.

## Development

```bash
git clone https://code.r3pek.org/r3pek/ha-mobius
cd ha-mobius
pip install "pytest-homeassistant[bluetooth]" -r requirements_test.txt
pip install python-mobius bleak-retry-connector
pytest tests/

cd frontend-src && npm install && npm test   # cards
```

CI (`.forgejo/workflows/test.yml`) installs the runtime requirements from
`manifest.json` and runs the tests on the oldest supported Home Assistant
(2026.8, with `pytest-homeassistant-custom-component==0.13.354`) and the
latest.

## License

GPLv2, see [`LICENSE`](./LICENSE).
