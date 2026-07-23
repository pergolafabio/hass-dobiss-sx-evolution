<h1 align="center">DOBISS SX Evolution - Home Assistant integration</h1>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=flat-square" alt="HACS Custom"></a>
  <a href="https://github.com/DaanVervacke/hass-dobiss-sx-evolution/releases"><img src="https://img.shields.io/github/v/release/DaanVervacke/hass-dobiss-sx-evolution?style=flat-square&label=version&sort=semver" alt="Latest release"></a>
  <a href="https://github.com/DaanVervacke/hass-dobiss-sx-evolution/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/DaanVervacke/hass-dobiss-sx-evolution/validate.yml?style=flat-square&label=hacs%20%2F%20hassfest" alt="Validate"></a>
  <a href="https://github.com/DaanVervacke/hass-dobiss-sx-evolution/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/DaanVervacke/hass-dobiss-sx-evolution/test.yml?style=flat-square&label=tests" alt="Tests"></a>
  <a href="https://www.home-assistant.io/"><img src="https://img.shields.io/badge/dynamic/json?url=https://raw.githubusercontent.com/DaanVervacke/hass-dobiss-sx-evolution/main/hacs.json&query=$.homeassistant&label=Home%20Assistant&prefix=%3E%3D&color=41BDF5&logo=home-assistant&logoColor=white&style=flat-square" alt="Home Assistant"></a>
  <a href="https://www.home-assistant.io/docs/quality_scale/"><img src="https://img.shields.io/badge/quality_scale-gold-gold.svg?style=flat-square" alt="Quality Scale"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/github/license/DaanVervacke/hass-dobiss-sx-evolution?style=flat-square" alt="License"></a>
</p>

---

Custom [Home Assistant](https://www.home-assistant.io/) integration for the
[DOBISS SX Evolution](https://dobiss.com/). Talks to the DOBISS CAN bus
(Max200 controller, 125 kbit/s) over a
[`socketcand`](https://github.com/linux-can/socketcand) TCP connection or a
USB CAN adapter (slcan, e.g. CANable) and exposes outputs as light, cover,
and switch entities.

## Table of contents

- [Features](#features)
- [Entities](#entities)
- [Prerequisites](#prerequisites)
- [Socketcand setup guide](#socketcand-setup-guide)
- [Installation](#installation)
- [Configuration](#configuration)
  - [Connection setup](#connection-setup)
  - [Adding modules](#adding-modules)
  - [Importing modules from the Max200](#importing-modules-from-the-max200)
  - [Configuring outputs](#configuring-outputs)
  - [Adding moods](#adding-moods)
  - [Reconfiguring the connection](#reconfiguring-the-connection)
- [Services](#services)
- [Known limitations](#known-limitations)
- [Removing the integration](#removing-the-integration)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- Local push only, no cloud, no polling
- Light entities for on/off and dimmable outputs
- Cover entities for shutter outputs (open, close, stop)
- Switch entities for generic on/off relay outputs
- Scene entities for DOBISS moods
- Diagnostic entities for bus connection status, reconnect count, and (when a
  Max200 link is configured) controller link status and last clock sync time
- Reconnects automatically with exponential backoff. Raises a repair issue and opens a
  **Reconnect** dialog if the bus stays down
- Requests a full state dump on startup and after each reconnect
- `dobiss_sx_evolution.refresh` service to trigger a manual state resync
- `dobiss_sx_evolution.sync_clock` service to trigger a manual Max200 clock sync
- Works with both socketcand (TCP) and USB CAN adapters (slcan)
- Optional Max200 link over TCP or serial for automatic module/mood import and clock sync

## Entities

### Lights

One `light` entity per configured light output. Brightness control is
available when the module is marked as a dimmer.

### Covers

One `cover` entity per configured shutter. Each shutter uses two physical
outputs (up and down). The bus does not report position, so covers use
`assumed_state` and `is_closed` is always unknown.

### Switches

One `switch` entity per configured switch output. Use this for generic
on/off relays that are not lights or shutters.

### Scenes

One `scene` entity per configured DOBISS mood. Activating it sends the mood
command on the CAN bus. Mood entities are attached to the hub device.

### Diagnostic entities

Created on the hub device:

| Entity | Type | Description |
|---|---|---|
| CAN bus connected | Binary sensor | On when the bus connection is active |
| CAN bus reconnections | Sensor | How many times the integration has reconnected since the last HA restart |
| Controller link | Binary sensor | On when the last clock sync to the Max200 succeeded. Only created when a Max200 serial port or network address is configured |
| Last clock sync | Sensor (timestamp) | When the last clock sync to the Max200 was attempted. Only created when a Max200 serial port or network address is configured |

## Prerequisites

- Home Assistant **2026.7.0** or newer
- One of:
  - A [`socketcand`](https://github.com/linux-can/socketcand) daemon
    reachable over TCP from Home Assistant (default: `can0`, port `29536`), or
  - A USB CAN adapter (slcan-compatible, e.g. CANable) plugged into the Home
    Assistant host and appearing as `/dev/ttyACM*`, `/dev/ttyUSB*`, or the
    Windows/macOS equivalent
- Optional: a serial or TCP link to the Max200 (DO5120) controller for
  automatic module/mood import and clock sync

See the [Socketcand setup guide](#socketcand-setup-guide) if you have not
set it up yet.

## Socketcand setup guide

`socketcand` is a TCP bridge between your CAN interface and network clients
like this integration.

### 1. Bring up the CAN interface

The Max200 runs at **125 kbit/s**.

```bash
sudo ip link set can0 type can bitrate 125000
sudo ip link set can0 up
```

Replace `can0` with your actual interface name if it differs. Check the
interface is up with `ip link show can0`.

### 2. Start socketcand

```bash
socketcand -i can0 -p 29536
```

You can make this persistent with systemd.

## Installation

### HACS (recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=DaanVervacke&repository=hass-dobiss-sx-evolution&category=integration)

Click the badge above to open this repository in HACS, then select
**Download**. After HACS finishes, restart Home Assistant.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=dobiss_sx_evolution)

Click the badge above to open the **Add integration** dialog for DOBISS SX
Evolution. The connection form opens directly. See
[Configuration](#configuration) for what each field expects.

#### Manual steps

If the badges above do not work in your browser:

1. Open HACS in your Home Assistant instance.
2. Search for **DOBISS SX Evolution** in the HACS search bar and install it.
3. Restart Home Assistant.
4. Go to **Settings** > **Devices & services** > **Add integration** and search for **DOBISS SX Evolution**.

If the search returns no results, add this repository as a custom repository
first:

1. Open HACS, click the three dots in the top right corner, and select **Custom repositories**.
2. Add `https://github.com/DaanVervacke/hass-dobiss-sx-evolution` with category **Integration**.
3. Search for **DOBISS SX Evolution** in HACS and install it.

### Manual

Copy `custom_components/dobiss_sx_evolution/` into your Home Assistant
`config/custom_components/` directory and restart.

## Configuration

Everything is configured through the Home Assistant UI.

### Connection setup

Go to **Settings** > **Devices & services** > **Add integration** and search
for **DOBISS SX Evolution**. Pick either **socketcand** or **USB CAN adapter**
on the first step.

**socketcand**

| Field | Default | Description |
|---|---|---|
| socketcand host | *required* | Hostname or IP address of the `socketcand` daemon |
| socketcand port | `29536` | TCP port the daemon listens on |
| CAN interface | `can0` | CAN interface name as configured in `socketcand` |
| Max200 serial port | *optional* | Serial port of the Max200 master module (SX-kabel). Optional, enables clock sync and module import |
| Max200 network address | *optional* | Hostname or IP address of the Max200 master module. Optional, enables clock sync and module import |

**USB CAN adapter**

| Field | Default | Description |
|---|---|---|
| Device path | *required* | Serial device path, picked from a dropdown of detected ports or typed manually (e.g. `/dev/ttyACM0`, `/dev/serial/by-id/...`) |
| Max200 serial port | *optional* | Serial port of the Max200 master module (SX-kabel). Optional, enables clock sync and module import |
| Max200 network address | *optional* | Hostname or IP address of the Max200 master module. Optional, enables clock sync and module import |

The adapter is opened as an `slcan` bus at 115200 baud. The bus itself runs
at 125 kbit/s (the Max200 line speed).

The integration probes the connection before saving. If the probe fails, a
`cannot_connect` error is shown and no entry is created.

Filling in either the Max200 serial port or the Max200 network address unlocks two
extra menu items on the DOBISS SX Evolution card: **Import modules from
Max200** and **Import moods from Max200**. Fill in only one of the two
fields, not both.

### Adding modules

After the connection entry is saved, add one **Module** subentry per physical
DOBISS module. Open the DOBISS SX Evolution card in **Settings** > **Devices &
services** and click **Add module**.

| Field | Required | Description |
|---|---|---|
| Module letter | Yes | Single letter A-Z identifying the module on the bus |
| Name | No | Defaults to `Module <letter>` |
| Dimmable | No | Enable for dimmer modules. Applies brightness support to every light on this module |

### Importing modules from the Max200

When a Max200 serial port or network address is configured, the DOBISS SX
Evolution card offers an **Import modules from Max200** menu entry. It
downloads the module list and output names from the Max200, then shows a
preview/confirm step listing the modules that will be imported. An
optional **Dimmer modules** multi-select on that same step lets you tick
which of the listed modules are dimmers; ticked modules get dimmable light
entities with a brightness slider. Confirming creates module subentries
for any modules that are not already configured. Modules that already
exist are skipped.

Every imported output starts out as a light. Change individual outputs to
shutter or switch afterwards from the module's **Reconfigure** menu.

Configuring either the serial port or the network address also enables clock
sync: Home Assistant syncs the Max200 clock every 4 hours. If both are
configured, the TCP connection is preferred.

### Configuring outputs

From each module's **Reconfigure** menu you can manage outputs:

- **Add light**: output number and an optional friendly name
- **Add shutter**: up-output number, down-output number and an optional friendly name
- **Add switch**: output number and an optional friendly name
- **Change output type**: pick an existing output and change it between light, shutter, and switch (only shown when the module has outputs)
- **Remove output**: select an existing output to remove (only shown when the module has outputs)
- **Edit module**: change the module letter, friendly name, or dimmable flag

Output numbers are entered with a 1-12 dropdown-validated number box that
defaults to the lowest free output on the module. Each output number can
only be claimed once per module. For shutters, the up and down output
numbers must be different and both unclaimed. When you change an output to
a shutter, the selected output becomes the up output and you are asked for
a down output. When you change a shutter to another type, only the up
output carries over.

Adding, editing, or removing an output saves immediately, and the
**Reconfigure** menu reappears afterwards so you can add the next output
right away. Pick **Done** from the menu to close it once you are finished.

### Adding moods

Add one **Mood** subentry per DOBISS mood (called *sferen* in MaxTool).
Open the DOBISS SX Evolution card in **Settings** > **Devices & services**
and click **Add mood**.

| Field | Required | Description |
|---|---|---|
| Mood number | Yes | The mood number from MaxTool's Sferen tab (0-99). Each number can only be used once |
| Name | No | Optional descriptive name, e.g. "All lights off" or "Coming home" |

Moods appear as scene entities in Home Assistant once added.

When a Max200 serial port or network address is configured, the DOBISS SX
Evolution card also offers an **Import moods from Max200** menu entry. It
downloads mood names from the Max200 and creates mood subentries for any
moods that are not already configured. Moods with no stored name, or with
the placeholder name `-`, are skipped during import; add those manually
with **Add mood** instead.

### Reconfiguring the connection

If the `socketcand` host/port/interface or the USB device path changes, open
the DOBISS SX Evolution card in **Settings** > **Devices & services** and use
**Reconfigure**. The form pre-fills the current values. The entry reloads
automatically on success.

## Services

### `dobiss_sx_evolution.refresh`

Asks the DOBISS controller to re-broadcast the current state of every
output. Use this when entity states in Home Assistant look out of sync
with reality.

This service takes no parameters.

### `dobiss_sx_evolution.sync_clock`

Sends the current time to the Max200 right away, instead of waiting for
the automatic sync. The Max200 uses its own clock to run its timer
programs. Needs a Max200 serial port or network address in the
connection settings.

This service takes no parameters.

## Known limitations

- The CAN bus does not report shutter position. `is_closed` is always
  unknown and `assumed_state` is `True`, so open/close/stop buttons stay
  available regardless of the last known state.

## Removing the integration

1. Go to **Settings** > **Devices & services**.
2. Find the **DOBISS SX Evolution** card and click the three-dot menu.
3. Select **Delete**.

Nothing changes on your DOBISS hardware or `socketcand` daemon.

## Troubleshooting

If something is not working, try these steps before filing an issue:

1. **Enable debug logging.** Open **Settings** > **Devices & services**, click
   the three-dot menu on the DOBISS SX Evolution entry, and select **Enable
   debug logging**. Reproduce the issue, then choose **Disable debug logging**
   from the same menu. Home Assistant will offer to download the captured log.

2. **Download diagnostics.** From the same three-dot menu, choose **Download
   diagnostics**. The resulting JSON redacts your connection details and is safe to
   attach to a GitHub issue.

3. **Common errors:**
   - *Cannot connect*: the `socketcand` daemon is unreachable at the
     configured host and port, or the USB CAN adapter cannot be opened.
     Check that the daemon is running (socketcand), or that the device path
     is correct and Home Assistant has permission to open it (USB).
   - *Cannot send*: a CAN frame write failed after the connection was
     established. The integration will try to reconnect automatically.
   - *Repair issue "cannot_connect"*: the CAN bus has been unreachable long
     enough for backoff to hit its ceiling. Home Assistant opens a
     **Reconnect** dialog on the integration; confirm or update the
     connection details there. The repair clears automatically once the
     bus reconnects. Use **Reconfigure** instead if you just want to change
     the connection settings without waiting for a connection loss.

4. **File an issue** at
   [github.com/DaanVervacke/hass-dobiss-sx-evolution/issues](https://github.com/DaanVervacke/hass-dobiss-sx-evolution/issues)
   and include the diagnostics JSON and the relevant log lines.

## License

[MIT](LICENSE) - Daan Vervacke ([@DaanVervacke](https://github.com/DaanVervacke))
