# cbpi4-BrewVision

This provides a CraftBeerPi plugin that listens for temperature updates from another python script. A separate script connects to the Blichmann BrewVision device (a Bluetooth thermometer) and pushes readings up to craftbeerpi.

## Pieces

| Piece | Role |
|---|---|
| `cbpi4_BrewVision` | Sensor plugin. Listens on `127.0.0.1:5599`. No Bluetooth. |
| `brewvision-collector` | Connects to the BrewVision and pushes JSON lines. |
| `brewvision-scan` | Finds the BrewVision MAC and verifies temperature readings. |

## Install the plugin

CraftBeerPi sensor plugin only (no Bluetooth dependencies):

```bash
pip install cbpi4-BrewVision
```

Collector and MAC scanner (adds `bleak` and `dbus-next`):

```bash
pip install "cbpi4-BrewVision[collector]"
```

Or the current GitHub `main` branch:

```bash
pip install "https://github.com/Btazbt/cbpi4-BrewVision/archive/main.zip#egg=cbpi4-BrewVision[collector]"
```

PyPI is updated when a GitHub release is published. Until that first release, use the GitHub zip command.

CraftBeerPi installed with pipx:

```bash
pipx runpip cbpi4 install cbpi4-BrewVision
# or with collector/scanner deps:
pipx runpip cbpi4 install "cbpi4-BrewVision[collector]"
```

Local checkout:

```bash
pip install -e .
# or: pip install -e ".[collector]"
```

Restart CraftBeerPi. Add a sensor of type **BrewVision**:

- MAC Address: `D0:B5:C2:AE:6B:3A` (blank accepts any). Use `brewvision-scan` to find the MAC address for your BrewVision.
- Listen Host: `127.0.0.1`
- Listen Port: `5599`
- Unit: `F` or `C`
- Offset: calibration, applied after the unit conversion

**BrewVision Battery** uses the same host, port, and MAC. It does not open its own connection.

## Collector status

There is no `controller.py` in this plugin. The process that talks to the thermometer is `brewvision-collector` (`brewvision_collector.py`). CraftBeerPi's sensor form only stores settings, so the live check is two extra sensors. On **Hardware → Sensors**, the **Value** column is updated by the plugin (the same place temperature shows up). You can also drop either sensor on the dashboard; leave Digits at **N/A** so the text is shown as-is. Do not assign these sensors to a kettle — kettle logic expects a number.

Add both:

| Sensor type | Value | What it means |
|---|---|---|
| **BrewVision Collector Status** | `Running` or `Not running` | A process command line is `brewvision-collector`, or Python is running `brewvision_collector.py` / `cbpi4_BrewVision.collector`. |
| **BrewVision Data Status** | `Received` or `No data` | This listener got a non-empty line within **Timeout** seconds (default 60). |

**BrewVision Collector Status** has one setting, **Interval** (default 5 seconds between checks). The check reads `/proc/<pid>/cmdline`. That file is world-readable on Raspberry Pi OS, so the collector still counts when it was started with `sudo`, as root, or from a different virtualenv. The match is the command name, not the Unix user and not the Python path. It does not use `psutil` and it does not need Bluetooth.

**BrewVision Data Status** uses the same **Listen Host** and **Listen Port** as the temperature sensor (`127.0.0.1` and `5599`). **Timeout** is how long a quiet listener stays `Received` before it flips to `No data`. A client that is connected but not sending lines stays `No data`. The temperature and battery sensors keep working on the same port; this sensor does not open a second connection.

When a value changes after the first reading, CraftBeerPi raises a notification (lower-right toast): collector running or not, and data received or not. The first reading after CraftBeerPi starts does not notify, so a restart while the collector is stopped stays quiet until the state actually changes.

Check it on the Pi after upgrading and restarting CraftBeerPi:

1. Hardware → Sensors → add **BrewVision Collector Status** and **BrewVision Data Status** (host `127.0.0.1`, port `5599`, timeout `60`).
2. With the collector stopped, the values settle on `Not running` and `No data`.
3. Start the collector, including under sudo or another venv:

```bash
sudo $(which brewvision-collector) D0:B5:C2:AE:6B:3A
```

4. Within one interval, Collector Status becomes `Running`. After a line arrives, Data Status becomes `Received`.
5. Stop the collector. Collector Status returns to `Not running` on the next check. Data Status stays `Received` until Timeout seconds pass with no line, then `No data`.

From a shell, the same process check is the command line (owner does not matter):

```bash
pgrep -af '[b]rewvision-collector|[b]rewvision_collector.py'
```

## Find the BrewVision MAC

After `pip install "cbpi4-BrewVision[collector]"`:

```bash
brewvision-scan
# or with a known address:
brewvision-scan D0:B5:C2:AE:6B:3A
```

From a local checkout you can also run `python3 tests/test_brewvision.py`.

## Run the collector

On the Pi, outside CraftBeerPi (its own terminal or a systemd unit):

```bash
pip install "cbpi4-BrewVision[collector]"
sudo $(which brewvision-collector) D0:B5:C2:AE:6B:3A
# optional host and port:
sudo $(which brewvision-collector) D0:B5:C2:AE:6B:3A 127.0.0.1 5599
```

`sudo` is required for `btmgmt sc off`. Prefer `sudo $(which brewvision-collector)` so sudo uses the same virtualenv/script as your install. From a local checkout, `sudo python3 brewvision_collector.py ...` still works via the thin root wrapper.

Start CraftBeerPi first so the port is open, then start the collector. If the plugin is not up yet, the collector keeps the thermometer link and retries the push.

Each line sent:

```json
{"mac":"D0:B5:C2:AE:6B:3A","temp_c":25.4,"battery":86}
```

## Restarting the thermometer link

Restart `brewvision-collector`. Do not restart CraftBeerPi for a dropped Bluetooth link. Power-cycle the BrewVision if its LED is off.

## Changelog

- **0.4.0** – Two sensors on Hardware → Sensors: **BrewVision Collector Status** (`Running` / `Not running`, from the collector command line) and **BrewVision Data Status** (`Received` / `No data`, last listener line within Timeout). Notifications when either value changes. Sensor pushes work with stock CraftBeerPi, whose `push_update` is synchronous.
- **0.3.0** – Plugin is a TCP listener only. Bluetooth moved to `brewvision_collector.py` / `brewvision-collector`.
- **0.2.0** – BlueZ inside the plugin (could hang CBPi startup).
- **0.1.0** – Bleak inside the plugin.

## License

Copyright (C) 2026 Brian C Thompson

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with this program. If not, see <https://www.gnu.org/licenses/>.
