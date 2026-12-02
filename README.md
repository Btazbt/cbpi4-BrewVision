# cbpi4-BrewVision

CraftBeerPi plugin that listens for temperature updates from a separate Python process. That process connects to a Blichmann BrewVision Bluetooth thermometer and pushes readings to CraftBeerPi.

`##:##:##:##:##:##` in the examples is a placeholder, not a device address. Use the thermometer's real MAC. The collector and the plugin both reject the placeholder.

## Pieces

| Piece | Role |
|---|---|
| `cbpi4_BrewVision` | Sensor plugin. Listens on `127.0.0.1:5599`. No Bluetooth. |
| `brewvision_collector.py` | Connects to the BrewVision and pushes JSON lines. |

## Install the plugin

```bash
cd cbpi4-BrewVision
pip install -e .
# or: pipx runpip cbpi4 install -e .
# or: pipx runpip cbpi4 install --force-reinstall ~/cbpi4/cbpi4-BrewVision
```

Restart CraftBeerPi. Add a sensor of type **BrewVision**:

- MAC Address: required. Find it with `bluetoothctl` or `test_brewvision.py`. `##:##:##:##:##:##` is rejected.
- Listen Host: `127.0.0.1`
- Listen Port: `5599`
- Unit: `F` or `C`
- Offset: calibration, applied after the unit conversion
- Stale Timeout: seconds without a valid reading before the value is cleared. Default `20` (a 15–30 second window). `0` disables it.

**BrewVision Battery** uses the same host, port, and MAC. It does not open its own connection. Its value stays empty until a real percentage arrives, so `0` is not shown just because nothing has been read.

Samples outside **-5°C to 110°C** are dropped by both the collector and the plugin. If the probe or the collector goes quiet for the stale timeout, the sensor clears its value and pushes that clear to CraftBeerPi so a kettle step does not keep using a frozen temperature.

## Network bind

The listener defaults to `127.0.0.1`, which only accepts connections from the Pi itself. Keep that when the collector runs on the same machine.

The TCP listener has **no authentication**. If Listen Host is `0.0.0.0` (or any other reachable address), anyone who can open a TCP connection to that port can inject temperature and battery readings. Do not bind a non-loopback address on a network you do not fully trust. The plugin logs a warning when it is asked to listen on `0.0.0.0`.

## Run the collector

On the Pi, outside CraftBeerPi (its own terminal or a systemd unit):

```bash
pip install bleak dbus-next
sudo python3 brewvision_collector.py ##:##:##:##:##:##
# optional host and port:
sudo python3 brewvision_collector.py ##:##:##:##:##:## 127.0.0.1 5599
```

Replace the placeholder with the real MAC before running. There is no built-in address.

`sudo` is only needed for `btmgmt`. Start CraftBeerPi first so the port is open. If the plugin is not up yet, the collector keeps the thermometer link and retries the push.

By default the collector does **not** power-cycle `hci0` and does **not** remove the BlueZ device. Reconnects stay fast and other BLE devices stay connected. Pass these only when pairing actually needs them:

```bash
# power-cycle the adapter once and disable LE Secure Connections
sudo python3 brewvision_collector.py --force-legacy --mac ##:##:##:##:##:##

# also drop the stored bond once
sudo python3 brewvision_collector.py --force-legacy --unpair --mac ##:##:##:##:##:##
```

`--force-legacy` drops other BLE connections on that adapter. It runs once per process, not on every reconnect. If the thermometer is not bonded and `Pair()` fails, the collector does that reset once by itself.

After a drop, BlueZ error, or adapter hiccup the collector reconnects. Failed attempts wait 2s, then 4, 8, 16, and at most 30 seconds. A session that delivered a temperature resets the wait to 2 seconds. D-Bus calls are timed out so a stuck reply cannot hang the process. If notifications go silent for 45 seconds while the link still looks connected, the collector reconnects. Battery level (`00002a19`) is read about once a minute.

Each line sent:

```json
{"mac":"##:##:##:##:##:##","temp_c":25.4,"battery":86}
```

## Restarting the thermometer link

Leave `brewvision_collector.py` running. It reconnects on its own. Do not restart CraftBeerPi for a dropped Bluetooth link. Power-cycle the BrewVision if its LED is off. Restart the collector with `--force-legacy` only when pairing itself is stuck.

## Changelog

- **0.4.0** – Reconnect with capped backoff, stale-reading watchdog, -5°C..110°C checks, battery polling, opt-in adapter reset, required MAC (no built-in address).
- **0.3.0** – Plugin is a TCP listener only. Bluetooth moved to `brewvision_collector.py`.
- **0.2.0** – BlueZ inside the plugin (could hang CBPi startup).
- **0.1.0** – Bleak inside the plugin.
