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

- MAC Address: required. `##:##:##:##:##:##` is a placeholder and is rejected. Use `brewvision-scan` with the real address to confirm it.
- Listen Host: `127.0.0.1`
- Listen Port: `5599`
- Unit: `F` or `C`
- Offset: calibration, applied after the unit conversion
- Stale Timeout: seconds without a valid reading before the value is cleared. Default `20` (a 15–30 second window). `0` disables it.

**BrewVision Battery** uses the same host, port, and MAC. It does not open its own connection. Its value stays empty until a real percentage arrives, so `0` is not shown just because nothing has been read.

Samples outside **-5°C to 110°C** are dropped. If the probe or the collector goes quiet for the stale timeout, the sensor clears its value so a kettle step does not keep using a frozen temperature.

## Collector status

There is no `controller.py` in this plugin. The process that talks to the thermometer is `brewvision-collector` (`brewvision_collector.py`). CraftBeerPi's sensor form only stores settings, so the live check is two extra sensors. On **Hardware → Sensors**, the **Value** column is a number updated by the plugin (the same place temperature shows up). You can also drop either sensor on the dashboard; set **Digits** to **0** so the value shows as `1` or `0`. These report a status flag. A kettle sensor slot is for the probe temperature.

Add both:

| Sensor type | Value | What it means |
|---|---|---|
| **BrewVision Collector Status** | `1` or `0` | `1` when a process command line is `brewvision-collector`, or Python is running `brewvision_collector.py` / `cbpi4_BrewVision.collector`. `0` when it is not. |
| **BrewVision Data Status** | `1` or `0` | `1` when this listener got a non-empty line within **Timeout** seconds (default 60). `0` when it has not. |

**BrewVision Collector Status** has one setting, **Interval** (default 5 seconds between checks). The check reads `/proc/<pid>/cmdline`. That file is world-readable on Raspberry Pi OS, so the collector still counts when it was started with `sudo`, as root, or from a different virtualenv. The match is the command name, not the Unix user and not the Python path. It does not use `psutil` and it does not need Bluetooth.

**BrewVision Data Status** uses the same **Listen Host** and **Listen Port** as the temperature sensor (`127.0.0.1` and `5599`). **Timeout** is how long a quiet listener stays `1` before it flips to `0`. A client that is connected but not sending lines stays `0`. The temperature and battery sensors keep working on the same port; this sensor does not open a second connection.

When a value changes after the first reading, CraftBeerPi raises a notification (lower-right toast): collector running or not, and data received or not. The toast text stays a sentence. The sensor value itself is only the number `1` or `0`. The first reading after CraftBeerPi starts does not notify, so a restart while the collector is stopped stays quiet until the state actually changes.

Check it on the Pi after upgrading and restarting CraftBeerPi:

1. Hardware → Sensors → add **BrewVision Collector Status** and **BrewVision Data Status** (host `127.0.0.1`, port `5599`, timeout `60`). On a dashboard widget, set Digits to `0`.
2. With the collector stopped, both values settle on `0`.
3. Start the collector, including under sudo or another venv:

```bash
sudo $(which brewvision-collector) ##:##:##:##:##:##
```

4. Within one interval, Collector Status becomes `1`. After a line arrives, Data Status becomes `1`.
5. Stop the collector. Collector Status returns to `0` on the next check. Data Status stays `1` until Timeout seconds pass with no line, then `0`.

From a shell, the same process check is the command line (owner does not matter):

```bash
pgrep -af '[b]rewvision-collector|[b]rewvision_collector.py'
```

## Find the BrewVision MAC

After `pip install "cbpi4-BrewVision[collector]"`:

```bash
brewvision-scan ##:##:##:##:##:##
```

Replace the placeholder with the thermometer's real MAC. There is no built-in address.

From a local checkout you can also run `python3 tests/test_brewvision.py`.

## Run the collector

On the Pi, outside CraftBeerPi (its own terminal or a systemd unit):

```bash
pip install "cbpi4-BrewVision[collector]"
sudo $(which brewvision-collector) ##:##:##:##:##:##
# optional host and port:
sudo $(which brewvision-collector) ##:##:##:##:##:## 127.0.0.1 5599
```

Replace the placeholder before running. Prefer `sudo $(which brewvision-collector)` so sudo uses the same virtualenv as your install. From a local checkout, `sudo python3 brewvision_collector.py ...` still works via the thin root wrapper.

`sudo` is only needed when `btmgmt` has to change adapter settings. By default the collector does **not** power-cycle `hci0` and does **not** remove the BlueZ device, so other BLE devices stay connected. Pass these only when pairing actually needs them:

```bash
sudo $(which brewvision-collector) --force-legacy --unpair --mac ##:##:##:##:##:##
```

`--force-legacy` power-cycles the adapter once and disables LE Secure Connections. `--unpair` removes this thermometer's BlueZ device once. Neither is repeated on every reconnect. If the thermometer is not bonded and `Pair()` fails, the collector does that reset once by itself.

After a drop, BlueZ error, or adapter hiccup the collector reconnects. Failed attempts wait 2s, then 4, 8, 16, and at most 30 seconds. A session that delivered a temperature resets the wait to 2 seconds. D-Bus calls are timed out. If notifications go silent for 45 seconds while the link still looks connected, the collector reconnects. Battery level (`00002a19`) is read about once a minute. Socket writes happen off the Bluetooth notification callback.

Start CraftBeerPi first so the port is open, then start the collector. If the plugin is not up yet, the collector keeps the thermometer link and retries the push.

## Network bind

The listener defaults to `127.0.0.1`, which only accepts connections from the Pi itself. Keep that when the collector runs on the same machine.

The TCP listener has **no authentication**. If Listen Host is `0.0.0.0` (or any other reachable address), anyone who can open a TCP connection to that port can inject temperature and battery readings. Do not bind a non-loopback address on a network you do not fully trust. The plugin logs a warning when it is asked to listen on `0.0.0.0`.

Each line sent:

```json
{"mac":"##:##:##:##:##:##","temp_c":25.4,"battery":86}
```

## Restarting the thermometer link

Leave `brewvision-collector` running. It reconnects on its own. Do not restart CraftBeerPi for a dropped Bluetooth link. Power-cycle the BrewVision if its LED is off. Restart the collector with `--force-legacy` only when pairing itself is stuck.

## Changelog

- **0.5.0** – Collector reconnects with capped backoff after a drop or BlueZ error, clears a stale temperature, and rejects readings outside -5°C to 110°C. Battery level is polled about once a minute. Adapter reset and unpair stay opt-in. A real MAC address is required; there is no built-in address.
- **0.4.1** – **BrewVision Collector Status** and **BrewVision Data Status** report `1` / `0` instead of text. Stock CraftBeerPi 4.4.1a1 with cbpi4gui 0.3.13 formats sensor values as numbers, and a text value blanked Hardware → Sensors after the first websocket update. Toasts stay human-readable. On a dashboard widget, set Digits to `0`.
- **0.4.0** – Two sensors on Hardware → Sensors: **BrewVision Collector Status** (`Running` / `Not running`, from the collector command line) and **BrewVision Data Status** (`Received` / `No data`, last listener line within Timeout). Notifications when either value changes. Sensor pushes work with stock CraftBeerPi, whose `push_update` is synchronous.
- **0.3.0** – Plugin is a TCP listener only. Bluetooth moved to `brewvision_collector.py` / `brewvision-collector`.
- **0.2.0** – BlueZ inside the plugin (could hang CBPi startup).
- **0.1.0** – Bleak inside the plugin.

## License

Copyright (C) 2026 Brian C Thompson

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with this program. If not, see <https://www.gnu.org/licenses/>.
