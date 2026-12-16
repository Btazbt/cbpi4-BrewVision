#!/usr/bin/env python3
# Copyright (C) 2026 Brian C Thompson
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""
BrewVision collector

Connects to a Blichmann BrewVision thermometer and pushes JSON lines to the
CraftBeerPi plugin:

    {"mac":"##:##:##:##:##:##","temp_c":25.4,"battery":86}

``##:##:##:##:##:##`` is a placeholder. A real MAC address is required.

The thermometer is LE-only, DisplayOnly, bonding + MITM, legacy pairing (no
Secure Connections). Pairing fails when the central asks for SC. This process
registers a KeyboardOnly agent with PIN 0000, tries to bond, and notifies on
ffa4 even if bonding fails.

Adapter power-cycles and BlueZ unpair are not done on every start. Pass
``--force-legacy`` and/or ``--unpair`` when a bond or Secure Connections
setting is actually in the way. If Pair() fails on an unpaired device, the
collector does that reset once and then leaves the adapter alone.

Requires: bleak, dbus-next
  pip install "cbpi4-BrewVision[collector]"

Usage:
    brewvision-collector install-service --mac ##:##:##:##:##:##
    brewvision-collector uninstall-service
    # debugging only, after stopping the service:
    brewvision-collector --mac ##:##:##:##:##:##
    brewvision-collector --force-legacy --unpair --mac ##:##:##:##:##:##
    # from a checkout, the root wrapper calls this module:
    python3 brewvision_collector.py ##:##:##:##:##:##
"""

# Do not add `from __future__ import annotations` in this file. dbus-next
# reads method annotations such as "o" and "s" when the agent class is
# defined. PEP 563 would store those with extra quotes and break pairing.
# Python 3.8/3.9 callers use typing.Optional instead of `X | None`.

import argparse
import asyncio
import json
import signal
import socket
import subprocess
import sys
import time
import traceback
from datetime import datetime
from typing import Optional

from .logic import (
    BACKOFF_MAX,
    BACKOFF_MIN,
    PLACEHOLDER_MAC,
    TEMP_MAX_C,
    TEMP_MIN_C,
    plan_retry,
    temp_in_range,
    validate_mac,
)

try:
    from bleak import BleakScanner
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData
    from dbus_next.aio import MessageBus
    from dbus_next import BusType, Variant
    from dbus_next.service import ServiceInterface, method

    _BLE_READY = True
except ImportError:
    _BLE_READY = False
    BleakScanner = None  # type: ignore
    BLEDevice = object  # type: ignore
    AdvertisementData = object  # type: ignore
    MessageBus = None  # type: ignore
    BusType = None  # type: ignore
    Variant = None  # type: ignore

    class ServiceInterface(object):
        """Stand-in so this module imports where bleak/dbus-next are absent."""

        def __init__(self, name):
            self.name = name

    def method(name=None, disabled=False):
        def decorator(fn):
            return fn

        return decorator


TARGET_PASSKEY = 0
TARGET_PIN = "0000"
ADAPTER = "hci0"
AGENT_PATH = "/brewvision/agent"
AGENT_CAPABILITY = "KeyboardOnly"

TEMP_UUID = "0000ffa4-0000-1000-8000-00805f9b34fb"
# Standard Battery Level characteristic (16-bit UUID 0x2A19).
BATTERY_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

SCAN_TIMEOUT = 12.0
CONNECT_SETTLE = 1.0
PAIR_TIMEOUT = 12.0
RECONNECT_TRIES = 4
DBUS_TIMEOUT = 8.0
NOTIFY_SILENCE_S = 45.0
BATTERY_POLL_S = 60.0
PUSH_TIMEOUT = 0.4
PUSH_QUEUE_MAX = 50

SCRIPT_START = None
PUSH_HOST = "127.0.0.1"
PUSH_PORT = 5599
CURRENT_MAC = ""
LAST_BATTERY = None
_push_sock = None
_push_queue = None
_push_task = None
_loop = None
_stop = None


def _require_ble():
    if not _BLE_READY:
        log("Missing dependency. Install with: pip install bleak dbus-next")
        raise SystemExit(1)


def configure_push_target(host, port, mac):
    """Point the push writer at the CraftBeerPi listener."""
    global PUSH_HOST, PUSH_PORT, CURRENT_MAC, LAST_BATTERY
    PUSH_HOST = host
    PUSH_PORT = int(port)
    CURRENT_MAC = mac
    LAST_BATTERY = None


def close_push_sock():
    """Close the TCP push socket. Safe to call more than once."""
    global _push_sock
    sock = _push_sock
    _push_sock = None
    if sock is None:
        return
    try:
        sock.close()
    except Exception:
        pass


def _queue_put(item, queue):
    if queue is None:
        return
    if queue.full():
        try:
            dropped = queue.get_nowait()
        except asyncio.QueueEmpty:
            dropped = None
        if dropped is None:
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
            return
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


def push(extra=None):
    """Queue one reading. The writer task performs the socket send."""
    enqueue_push(extra)


def enqueue_push(extra=None):
    """Queue one JSON payload. Never opens a socket and never blocks.

    D-Bus notification callbacks call this. A writer task owns ``_push_sock``.
    """
    payload = {"mac": CURRENT_MAC}
    if extra:
        payload.update(extra)
    if LAST_BATTERY is not None and "battery" not in payload:
        payload["battery"] = LAST_BATTERY
    loop = _loop
    queue = _push_queue
    if loop is None or queue is None:
        return

    def _put(item=payload, q=queue):
        _queue_put(item, q)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        _put()
        return
    try:
        loop.call_soon_threadsafe(_put)
    except RuntimeError:
        pass


async def _send_payload(payload):
    global _push_sock
    line = (json.dumps(payload) + "\n").encode()
    loop = asyncio.get_running_loop()

    def _send():
        global _push_sock
        created = False
        if _push_sock is None:
            sock = socket.create_connection((PUSH_HOST, PUSH_PORT), timeout=PUSH_TIMEOUT)
            sock.settimeout(PUSH_TIMEOUT)
            _push_sock = sock
            created = True
        _push_sock.sendall(line)
        return created

    try:
        created = await loop.run_in_executor(None, _send)
    except Exception as exc:
        close_push_sock()
        log("[PUSH] %s:%s not ready (%s)" % (PUSH_HOST, PUSH_PORT, exc))
        return
    if created:
        log("[PUSH] connected to %s:%s" % (PUSH_HOST, PUSH_PORT))


async def _push_writer():
    try:
        while True:
            item = await _push_queue.get()
            if item is None:
                return
            await _send_payload(item)
    finally:
        close_push_sock()


def start_push_writer():
    """Start the background writer on the running loop."""
    global _push_queue, _push_task, _loop
    loop = asyncio.get_running_loop()
    if _push_task is not None and not _push_task.done() and _loop is loop:
        return
    _loop = loop
    _push_queue = asyncio.Queue(maxsize=PUSH_QUEUE_MAX)
    _push_task = loop.create_task(_push_writer())


async def stop_push_writer():
    """Stop the writer and close ``_push_sock``."""
    global _push_task, _push_queue, _loop
    task = _push_task
    queue = _push_queue
    if queue is not None and task is not None and not task.done():
        _queue_put(None, queue)
        try:
            await asyncio.wait_for(task, timeout=2.0)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as exc:
            log("[PUSH] writer stopped: %s" % exc)
    close_push_sock()
    _push_task = None
    _push_queue = None
    _loop = None


def c_to_f(c):
    return c * 9.0 / 5.0 + 32.0


def format_elapsed(seconds):
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%d:%02d" % (minutes, secs)


def log(msg=""):
    print(msg, flush=True)


def run_cmd(args, timeout=8):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()
    except FileNotFoundError:
        return -1, "", "not found"
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as exc:
        return -1, "", str(exc)


def force_legacy_pairing():
    """Power-cycle the adapter and disable LE Secure Connections.

    This drops other BLE connections on the adapter. Call it only for an
    explicit ``--force-legacy`` or a one-time pairing recovery.
    """
    log("[SC] Forcing LE Legacy pairing (disable Secure Connections) ...")
    log("     Power-cycling %s. Other BLE devices on this adapter will drop." % ADAPTER)
    rc, out, err = run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "power", "off"])
    log("     btmgmt power off: rc=%s %s" % (rc, out or err))
    rc, out, err = run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "sc", "off"])
    log("     btmgmt sc off: rc=%s %s" % (rc, out or err))
    sc_off = rc == 0
    run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "le", "on"])
    run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "connectable", "on"])
    rc, out, err = run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "bondable", "on"])
    log("     btmgmt bondable on: rc=%s %s" % (rc, out or err))
    rc, out, err = run_cmd(["sudo", "btmgmt", "-i", ADAPTER, "power", "on"])
    log("     btmgmt power on: rc=%s %s" % (rc, out or err))
    if sc_off:
        log("     Secure Connections disabled (Legacy preferred).")
    else:
        log("     WARNING: btmgmt sc off failed; BlueZ may still set SC.")
    log("")
    return sc_off


def gentle_adapter_setup():
    """Enable LE and bonding without powering the adapter off."""
    log("[SC] Not power-cycling the adapter.")
    log("     Other BLE devices stay up. Pass --force-legacy if pairing fails")
    log("     because BlueZ requests Secure Connections.")
    commands = (
        ["sudo", "btmgmt", "-i", ADAPTER, "le", "on"],
        ["sudo", "btmgmt", "-i", ADAPTER, "connectable", "on"],
        ["sudo", "btmgmt", "-i", ADAPTER, "bondable", "on"],
        ["sudo", "btmgmt", "-i", ADAPTER, "power", "on"],
    )
    for args in commands:
        rc, out, err = run_cmd(args)
        log("     btmgmt %s: rc=%s %s" % (args[-1], rc, out or err))
    log("")


def stop_requested():
    return _stop is not None and _stop.is_set()


def _install_stop(loop):
    global _stop
    _stop = asyncio.Event()

    def _request():
        if _stop is not None and not _stop.is_set():
            _stop.set()
            log("\nStop requested.")

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request)
        except (NotImplementedError, RuntimeError):
            pass
    return _stop


async def _sleep_or_stop(seconds):
    """Sleep, returning True early when a stop was requested."""
    if seconds < 0:
        seconds = 0
    if _stop is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(_stop.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


class LegacyPasskeyAgent(ServiceInterface):
    def __init__(self, passkey, pin):
        super(LegacyPasskeyAgent, self).__init__("org.bluez.Agent1")
        self.passkey = passkey
        self.pin = pin

    @method()
    def Release(self):
        log("[AGENT] Release()")

    @method()
    def RequestPinCode(self, device: "o") -> "s":
        log("[AGENT] RequestPinCode -> '%s'" % self.pin)
        return self.pin

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s"):
        log("[AGENT] DisplayPinCode %s" % pincode)

    @method()
    def RequestPasskey(self, device: "o") -> "u":
        log("[AGENT] RequestPasskey -> %04d" % self.passkey)
        return self.passkey

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
        log("[AGENT] DisplayPasskey %06d" % passkey)

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u"):
        log("[AGENT] RequestConfirmation %06d -> accept" % passkey)

    @method()
    def RequestAuthorization(self, device: "o"):
        log("[AGENT] RequestAuthorization -> accept")

    @method()
    def AuthorizeService(self, device: "o", uuid: "s"):
        log("[AGENT] AuthorizeService %s -> accept" % uuid)

    @method()
    def Cancel(self):
        log("[AGENT] Cancel()")


async def get_managed_objects(bus):
    intro = await asyncio.wait_for(bus.introspect("org.bluez", "/"), timeout=DBUS_TIMEOUT)
    obj = bus.get_proxy_object("org.bluez", "/", intro)
    mgr = obj.get_interface("org.freedesktop.DBus.ObjectManager")
    return await asyncio.wait_for(mgr.call_get_managed_objects(), timeout=DBUS_TIMEOUT)


async def find_device_path(bus, mac):
    objects = await get_managed_objects(bus)
    wanted = mac.upper()
    for path, ifaces in objects.items():
        props = ifaces.get("org.bluez.Device1")
        if not props:
            continue
        addr = props.get("Address")
        if addr and str(addr.value).upper() == wanted:
            return path
    return None


async def remove_device(bus, mac):
    path = await find_device_path(bus, mac)
    if not path:
        log("  No existing BlueZ object for %s" % mac)
        return
    log("  Removing %s" % path)
    try:
        adapter_path = "/org/bluez/%s" % ADAPTER
        intro = await asyncio.wait_for(
            bus.introspect("org.bluez", adapter_path), timeout=DBUS_TIMEOUT
        )
        obj = bus.get_proxy_object("org.bluez", adapter_path, intro)
        adapter = obj.get_interface("org.bluez.Adapter1")
        await asyncio.wait_for(adapter.call_remove_device(path), timeout=DBUS_TIMEOUT)
        log("  Removed.")
        await asyncio.sleep(0.4)
    except asyncio.TimeoutError:
        log("  Remove timed out")
    except Exception as exc:
        log("  Remove note: %s" % exc)


async def setup_adapter(bus):
    adapter_path = "/org/bluez/%s" % ADAPTER
    intro = await asyncio.wait_for(
        bus.introspect("org.bluez", adapter_path), timeout=DBUS_TIMEOUT
    )
    obj = bus.get_proxy_object("org.bluez", adapter_path, intro)
    props = obj.get_interface("org.freedesktop.DBus.Properties")
    for name, val in (("Powered", True), ("Pairable", True), ("Discoverable", True)):
        try:
            await asyncio.wait_for(
                props.call_set("org.bluez.Adapter1", name, Variant("b", val)),
                timeout=DBUS_TIMEOUT,
            )
            log("  Adapter %s = %s" % (name, val))
        except Exception as exc:
            log("  Adapter %s note: %s" % (name, exc))


async def register_agent(bus):
    agent = LegacyPasskeyAgent(TARGET_PASSKEY, TARGET_PIN)
    bus.export(AGENT_PATH, agent)
    try:
        intro = await asyncio.wait_for(
            bus.introspect("org.bluez", "/org/bluez"), timeout=DBUS_TIMEOUT
        )
        obj = bus.get_proxy_object("org.bluez", "/org/bluez", intro)
        manager = obj.get_interface("org.bluez.AgentManager1")
        await asyncio.wait_for(
            manager.call_register_agent(AGENT_PATH, AGENT_CAPABILITY),
            timeout=DBUS_TIMEOUT,
        )
        await asyncio.wait_for(
            manager.call_request_default_agent(AGENT_PATH),
            timeout=DBUS_TIMEOUT,
        )
    except Exception:
        try:
            bus.unexport(AGENT_PATH)
        except Exception:
            pass
        raise
    log(
        "  Agent: %s, passkey=%04d, pin='%s'"
        % (AGENT_CAPABILITY, TARGET_PASSKEY, TARGET_PIN)
    )
    return manager


async def unregister_agent(bus, manager):
    if manager:
        try:
            await asyncio.wait_for(
                manager.call_unregister_agent(AGENT_PATH), timeout=DBUS_TIMEOUT
            )
        except Exception:
            pass
    try:
        bus.unexport(AGENT_PATH)
    except Exception:
        pass


async def is_connected(bus, path):
    intro = await asyncio.wait_for(bus.introspect("org.bluez", path), timeout=DBUS_TIMEOUT)
    obj = bus.get_proxy_object("org.bluez", path, intro)
    props = obj.get_interface("org.freedesktop.DBus.Properties")
    connected = await asyncio.wait_for(
        props.call_get("org.bluez.Device1", "Connected"), timeout=DBUS_TIMEOUT
    )
    return bool(connected.value)


async def is_paired(bus, path):
    """Return True/False, or None when BlueZ did not answer."""
    try:
        intro = await asyncio.wait_for(
            bus.introspect("org.bluez", path), timeout=DBUS_TIMEOUT
        )
        obj = bus.get_proxy_object("org.bluez", path, intro)
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        paired = await asyncio.wait_for(
            props.call_get("org.bluez.Device1", "Paired"), timeout=DBUS_TIMEOUT
        )
        return bool(paired.value)
    except asyncio.TimeoutError:
        log("  Paired check timed out")
        return None
    except Exception as exc:
        log("  Paired check note: %s" % exc)
        return None


async def bluez_connect(bus, path, timeout=12.0):
    try:
        intro = await asyncio.wait_for(
            bus.introspect("org.bluez", path), timeout=DBUS_TIMEOUT
        )
        obj = bus.get_proxy_object("org.bluez", path, intro)
        device = obj.get_interface("org.bluez.Device1")
        try:
            await asyncio.wait_for(device.call_connect(), timeout=timeout)
        except Exception as exc:
            log("  Connect() note: %s: %s" % (type(exc).__name__, exc))
        await asyncio.sleep(0.4)
        ok = await is_connected(bus, path)
        log("  Connected: %s" % ok)
        return ok
    except asyncio.TimeoutError:
        log("  Connect check timed out")
        return False


async def pair_legacy_passkey(bus, device_path):
    """Connect, try Pair with PIN 0000. Do not drop the link on failure."""
    log("  Connect() before pair ...")
    await bluez_connect(bus, device_path)
    await asyncio.sleep(CONNECT_SETTLE)

    intro = await asyncio.wait_for(
        bus.introspect("org.bluez", device_path), timeout=DBUS_TIMEOUT
    )
    obj = bus.get_proxy_object("org.bluez", device_path, intro)
    device = obj.get_interface("org.bluez.Device1")

    log(
        "  Pair() passkey %04d / PIN %s (timeout %.0fs) ..."
        % (TARGET_PASSKEY, TARGET_PIN, PAIR_TIMEOUT)
    )
    try:
        await asyncio.wait_for(device.call_pair(), timeout=PAIR_TIMEOUT)
        log("  Pair() returned OK")
    except asyncio.TimeoutError:
        log("  Pair() timed out — device may drop the link. Will reconnect now.")
        return False
    except Exception as exc:
        log("  Pair() FAILED: %s: %s" % (type(exc).__name__, exc))
        return False

    try:
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        paired = await asyncio.wait_for(
            props.call_get("org.bluez.Device1", "Paired"), timeout=DBUS_TIMEOUT
        )
        log("  Paired = %s" % paired.value)
        return bool(paired.value)
    except Exception:
        return False


async def ensure_bluez_object(bus, mac):
    path = await find_device_path(bus, mac)
    if path:
        return path
    adapter_path = "/org/bluez/%s" % ADAPTER
    intro = await asyncio.wait_for(
        bus.introspect("org.bluez", adapter_path), timeout=DBUS_TIMEOUT
    )
    obj = bus.get_proxy_object("org.bluez", adapter_path, intro)
    adapter = obj.get_interface("org.bluez.Adapter1")
    try:
        await asyncio.wait_for(
            adapter.call_set_discovery_filter({"Transport": Variant("s", "le")}),
            timeout=DBUS_TIMEOUT,
        )
    except Exception:
        pass
    try:
        await asyncio.wait_for(adapter.call_start_discovery(), timeout=DBUS_TIMEOUT)
    except Exception as exc:
        log("  Discovery note: %s" % exc)
    try:
        for _ in range(int(SCAN_TIMEOUT * 2)):
            if stop_requested():
                break
            path = await find_device_path(bus, mac)
            if path:
                break
            await asyncio.sleep(0.5)
    finally:
        try:
            await asyncio.wait_for(adapter.call_stop_discovery(), timeout=DBUS_TIMEOUT)
        except Exception:
            pass
    return path


async def reconnect_fast(bus, mac, path):
    """Get a live connection as fast as possible after a failed pair."""
    log("[RECONNECT] Opening link for notifications ...")
    try:
        if path and await is_connected(bus, path):
            log("  Still connected — using existing link")
            return path
    except asyncio.TimeoutError:
        log("  Connected check timed out")

    if path:
        for i in range(1, RECONNECT_TRIES + 1):
            if stop_requested():
                return None
            log("  Connect attempt %s/%s ..." % (i, RECONNECT_TRIES))
            if await bluez_connect(bus, path, timeout=8.0):
                return path
            await asyncio.sleep(0.3)

    log("  Not connected. Short LE scan for a fresh advertisement ...")
    path = await ensure_bluez_object(bus, mac)
    if not path:
        log("  Device not advertising. Power-cycle BrewVision (blue LED) and rerun.")
        return None
    log("  Device path: %s" % path)
    if await bluez_connect(bus, path, timeout=12.0):
        return path
    return None


def handle_temp_bytes(data, source="ffa4"):
    """Print and queue one temperature sample. Return False if it was dropped.

    The socket write happens on the push-writer task, not in this caller.
    """
    global SCRIPT_START
    if not data or len(data) < 2:
        return False
    try:
        raw_c = float(data[0]) + float(data[1]) / 10.0
    except (TypeError, ValueError, IndexError):
        return False
    if not temp_in_range(raw_c):
        try:
            raw_hex = bytes(data).hex()
        except Exception:
            raw_hex = "?"
        log(
            "  rejecting out-of-range temperature %.1f °C (allowed %.0f to %.0f) raw %s"
            % (raw_c, TEMP_MIN_C, TEMP_MAX_C, raw_hex)
        )
        return False
    if SCRIPT_START is None:
        SCRIPT_START = time.monotonic()
    temp_f = c_to_f(raw_c)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    elapsed = format_elapsed(time.monotonic() - SCRIPT_START)
    try:
        raw_hex = bytes(data).hex()
    except Exception:
        raw_hex = "?"
    print(
        "%s  |  +%7s  |  %5.1f °C  |  %5.1f °F  |  raw: %s  (%s)"
        % (now, elapsed, raw_c, temp_f, raw_hex, source),
        flush=True,
    )
    push({"temp_c": round(raw_c, 2)})
    return True


def print_temp(data, source="ffa4"):
    """Compatibility name for the temperature notification handler."""
    return handle_temp_bytes(data, source)


async def find_char_path(bus, device_path, uuid):
    objects = await get_managed_objects(bus)
    wanted = uuid.lower()
    prefix = device_path
    for path, ifaces in objects.items():
        if not str(path).startswith(prefix):
            continue
        props = ifaces.get("org.bluez.GattCharacteristic1")
        if not props:
            continue
        char_uuid = props.get("UUID")
        if char_uuid and str(char_uuid.value).lower() == wanted:
            return path
    return None


async def read_battery(bus, device_path):
    """Read Battery Level (00002a19) and queue it. Errors are logged, not fatal."""
    global LAST_BATTERY
    try:
        batt_path = await find_char_path(bus, device_path, BATTERY_UUID)
        if not batt_path:
            return
        bintro = await asyncio.wait_for(
            bus.introspect("org.bluez", batt_path), timeout=DBUS_TIMEOUT
        )
        bobj = bus.get_proxy_object("org.bluez", batt_path, bintro)
        bchar = bobj.get_interface("org.bluez.GattCharacteristic1")
        val = await asyncio.wait_for(bchar.call_read_value({}), timeout=DBUS_TIMEOUT)
        raw = bytes(val)
        if not raw:
            return
        level = int(raw[0])
        if level < 0 or level > 100:
            log("  Battery rejected: %s" % level)
            return
        changed = level != LAST_BATTERY
        LAST_BATTERY = level
        if changed:
            log("  Battery: %s%%" % LAST_BATTERY)
        push({"battery": LAST_BATTERY})
    except asyncio.TimeoutError:
        log("  Battery read timed out")
    except Exception as exc:
        log("  Battery: %s" % exc)


async def monitor_via_bluez(bus, device_path):
    """StartNotify on ffa4. Returns monitored, failed, or stopped.

    ``monitored`` means at least one in-range temperature was delivered.
    A connected-but-silent link is treated as a hang and ends the session.
    """
    try:
        intro = await asyncio.wait_for(
            bus.introspect("org.bluez", device_path), timeout=DBUS_TIMEOUT
        )
        obj = bus.get_proxy_object("org.bluez", device_path, intro)
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        resolved = await asyncio.wait_for(
            props.call_get("org.bluez.Device1", "ServicesResolved"),
            timeout=DBUS_TIMEOUT,
        )
        if not resolved.value:
            log("  Waiting for services ...")
            for _ in range(20):
                if stop_requested():
                    return "stopped"
                await asyncio.sleep(0.25)
                resolved = await asyncio.wait_for(
                    props.call_get("org.bluez.Device1", "ServicesResolved"),
                    timeout=DBUS_TIMEOUT,
                )
                if resolved.value:
                    break
    except Exception as exc:
        log("  Service resolve note: %s" % exc)

    char_path = await find_char_path(bus, device_path, TEMP_UUID)
    if not char_path:
        log("  ffa4 characteristic not in BlueZ cache yet")
        return "failed"

    log("  ffa4 path: %s" % char_path)
    cintro = await asyncio.wait_for(
        bus.introspect("org.bluez", char_path), timeout=DBUS_TIMEOUT
    )
    cobj = bus.get_proxy_object("org.bluez", char_path, cintro)
    char = cobj.get_interface("org.bluez.GattCharacteristic1")
    cprops = cobj.get_interface("org.freedesktop.DBus.Properties")
    state = {"last_temp": None}

    def on_props(interface_name, changed, invalidated):
        if interface_name != "org.bluez.GattCharacteristic1":
            return
        if "Value" not in changed:
            return
        raw = changed["Value"].value
        try:
            data = bytes(raw)
        except Exception:
            return
        if handle_temp_bytes(data, "bluez"):
            state["last_temp"] = time.monotonic()

    cprops.on_properties_changed(on_props)

    try:
        await asyncio.wait_for(char.call_start_notify(), timeout=DBUS_TIMEOUT)
    except Exception as exc:
        log("  StartNotify failed: %s" % exc)
        return "failed"

    await read_battery(bus, device_path)
    last_batt_poll = time.monotonic()
    started = time.monotonic()

    log("  Notifications ON — monitoring (Ctrl+C to stop)")
    log("  Battery poll every %.0fs (00002a19). Silence reconnect %.0fs." % (
        BATTERY_POLL_S, NOTIFY_SILENCE_S
    ))
    log("")
    log(
        f"{'Timestamp':<19}  |  {'Elapsed':>8}  |  "
        f"{'°C':>7}  |  {'°F':>7}  |  raw"
    )
    log("-" * 80)

    while not stop_requested():
        try:
            connected = await is_connected(bus, device_path)
        except asyncio.TimeoutError:
            log("\n[WATCHDOG] BlueZ Connected check timed out. Reconnecting.")
            break
        except Exception as exc:
            log("\n[WATCHDOG] BlueZ Connected check failed: %s" % exc)
            break
        if not connected:
            log("\nDevice disconnected.")
            break
        now = time.monotonic()
        anchor = state["last_temp"] if state["last_temp"] is not None else started
        if now - anchor >= NOTIFY_SILENCE_S:
            log(
                "\n[WATCHDOG] No temperature for %.0fs. Reconnecting."
                % NOTIFY_SILENCE_S
            )
            break
        if now - last_batt_poll >= BATTERY_POLL_S:
            await read_battery(bus, device_path)
            last_batt_poll = time.monotonic()
        if await _sleep_or_stop(1.0):
            break

    if stop_requested():
        return "stopped"
    if state["last_temp"] is not None:
        return "monitored"
    return "failed"


async def scan_bleak(mac) -> Optional[BLEDevice]:
    mac = mac.upper()
    found = {"device": None}

    def on_detect(device, adv):
        if device.address.upper() == mac:
            found["device"] = device
            name = device.name or adv.local_name or "Unknown"
            rssi = getattr(adv, "rssi", None)
            log("  Found: %s  [%s]  RSSI: %s dBm" % (name, device.address, rssi))

    scanner = BleakScanner(detection_callback=on_detect)
    await scanner.start()
    try:
        end = time.monotonic() + SCAN_TIMEOUT
        while time.monotonic() < end and found["device"] is None and not stop_requested():
            await asyncio.sleep(0.4)
    finally:
        try:
            await scanner.stop()
        except Exception:
            pass
    return found["device"]


async def one_attempt(mac, prep, unpair):
    """One connect/notify session.

    ``prep`` is ``legacy`` (power-cycle, SC off), ``gentle`` (no power cycle),
    or ``none`` (leave the adapter completely alone).

    Returns ``monitored``, ``failed``, ``need-recover``, or ``stopped``.
    """
    _require_ble()
    if prep == "legacy":
        force_legacy_pairing()
    elif prep == "gentle":
        gentle_adapter_setup()
    else:
        log("[ADAPTER] Fast reconnect (no power cycle, no btmgmt, no unpair).")

    bus = None
    agent_manager = None
    try:
        if stop_requested():
            return "stopped"
        log("[1] System D-Bus ...")
        bus = await asyncio.wait_for(
            MessageBus(bus_type=BusType.SYSTEM).connect(), timeout=10.0
        )
        log("    OK")

        log("[2] Adapter Pairable/Powered ...")
        await setup_adapter(bus)

        if unpair:
            log("[3] Removing BlueZ device (--unpair or pairing recovery) ...")
            await remove_device(bus, mac)
        else:
            log("[3] Keeping existing BlueZ device/bond")

        if stop_requested():
            return "stopped"

        log("[4] Register passkey agent ...")
        agent_manager = await register_agent(bus)

        log("[5] LE scan ...")
        device = None
        try:
            device = await scan_bleak(mac)
        except Exception as exc:
            log("  Bleak scan note: %s" % exc)
        path = await find_device_path(bus, mac)
        if not path:
            log("  BlueZ has no object yet — discovering ...")
            path = await ensure_bluez_object(bus, mac)
        if not path and device is None:
            log("Device not found. Power-cycle BrewVision and rerun while the LED flashes blue.")
            return "failed"
        if path:
            log("  Device path: %s" % path)

        if stop_requested():
            return "stopped"

        if path:
            paired_state = await is_paired(bus, path)
            if paired_state is True:
                log("[6] Already paired — skipping Pair()")
            elif paired_state is None:
                log("[6] Could not read Paired — connecting without a reset")
            else:
                log("[6] Attempt Legacy + passkey bond (optional) ...")
                paired = await pair_legacy_passkey(bus, path)
                if paired:
                    log("  Bond succeeded")
                else:
                    log("  Bond failed — continuing without bond")
                    if prep != "legacy":
                        return "need-recover"

        if stop_requested():
            return "stopped"

        log("")
        path = await reconnect_fast(bus, mac, path)
        if not path:
            return "stopped" if stop_requested() else "failed"

        log("[NOTIFY] ffa4 via BlueZ on the live connection ...")
        status = await monitor_via_bluez(bus, path)
        if status == "failed":
            log("  BlueZ notify did not start. Reconnecting once more ...")
            path = await reconnect_fast(bus, mac, path)
            if not path:
                return "stopped" if stop_requested() else "failed"
            status = await monitor_via_bluez(bus, path)
        return status
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log("\n[SESSION] %s: %s" % (type(exc).__name__, exc))
        log(traceback.format_exc().rstrip())
        return "failed"
    finally:
        if bus is not None and agent_manager is not None:
            await unregister_agent(bus, agent_manager)
        elif bus is not None:
            try:
                bus.unexport(AGENT_PATH)
            except Exception:
                pass
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:
                pass


async def reconnect_loop(mac, force_legacy, unpair):
    """Keep the thermometer link up. Back off on failures, cap the wait."""
    delay = BACKOFF_MIN
    legacy_done = False
    gentle_done = False
    unpair_pending = bool(unpair)
    legacy_pending = bool(force_legacy)
    attempt = 0
    while not stop_requested():
        attempt += 1
        if legacy_pending and not legacy_done:
            prep = "legacy"
        elif not gentle_done:
            prep = "gentle"
        else:
            prep = "none"
        do_unpair = unpair_pending
        log("")
        log("[ATTEMPT] %s (adapter=%s, unpair=%s)" % (attempt, prep, do_unpair))
        try:
            result = await one_attempt(mac, prep, do_unpair)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log("[RETRY] %s: %s" % (type(exc).__name__, exc))
            log(traceback.format_exc().rstrip())
            result = "failed"
        if prep == "legacy":
            legacy_done = True
            legacy_pending = False
            # Legacy setup already brought the adapter up. Don't btmgmt again.
            gentle_done = True
        if prep == "gentle":
            gentle_done = True
        unpair_pending = False

        if result == "need-recover" and not legacy_done:
            log("[RECOVER] Pairing did not succeed. One LE Legacy reset and unpair, then retry.")
            log("[RECOVER] This power-cycles the adapter once and can drop other BLE devices.")
            try:
                result = await one_attempt(mac, "legacy", True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log("[RETRY] %s: %s" % (type(exc).__name__, exc))
                log(traceback.format_exc().rstrip())
                result = "failed"
            legacy_done = True
            gentle_done = True

        if result == "stopped" or stop_requested():
            log("Stopping.")
            return

        healthy = result == "monitored"
        sleep_for, delay = plan_retry(delay, healthy)
        if healthy:
            log("[RETRY] link ended; reconnecting in %.0fs" % sleep_for)
        else:
            log("[RETRY] no temperature delivered; reconnecting in %.0fs" % sleep_for)
        if await _sleep_or_stop(sleep_for):
            log("Stopping.")
            return


def log_banner(args):
    log("=" * 64)
    log("BrewVision collector – push readings to CraftBeerPi")
    log("=" * 64)
    log("MAC:              %s" % args.mac)
    log("CBPi listener:    %s:%s" % (args.host, args.port))
    log("Device profile:   DisplayOnly + MITM + LE Legacy only (no SC)")
    log("Passkey/PIN:      %s" % TARGET_PIN)
    log("Agent capability: %s" % AGENT_CAPABILITY)
    log("Pair timeout:     %.0fs (then reconnect immediately)" % PAIR_TIMEOUT)
    if args.force_legacy:
        log("Adapter reset:    once at startup (--force-legacy)")
    else:
        log("Adapter reset:    only if an unpaired device fails Pair()")
    log("Unpair on start:  %s" % ("once (--unpair)" if args.unpair else "no"))
    log("Reconnect backoff: %.0fs .. %.0fs" % (BACKOFF_MIN, BACKOFF_MAX))
    log("Temperature range: %.0f°C .. %.0f°C" % (TEMP_MIN_C, TEMP_MAX_C))
    log("")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="brewvision-collector",
        description="Push Blichmann BrewVision BLE readings to CraftBeerPi.",
        epilog=(
            "Examples:\n"
            "  brewvision-collector install-service --mac ##:##:##:##:##:##\n"
            "  brewvision-collector uninstall-service\n"
            "  brewvision-collector --mac ##:##:##:##:##:##\n"
            "  brewvision-collector ##:##:##:##:##:## 127.0.0.1 5599\n"
            "  brewvision-collector --force-legacy --unpair --mac ##:##:##:##:##:##\n"
            "\n"
            "install-service is how the collector should be started. The last three\n"
            "examples are for a one-off debug run with the service stopped.\n"
            "%s is a placeholder and is rejected. There is no built-in MAC.\n"
            "--force-legacy power-cycles the adapter once (other BLE devices drop).\n"
            "--unpair removes this thermometer's BlueZ device once.\n" % PLACEHOLDER_MAC
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("mac", nargs="?", help="Thermometer MAC address")
    parser.add_argument("host", nargs="?", help="CraftBeerPi listen host (default 127.0.0.1)")
    parser.add_argument("port", nargs="?", type=int, help="CraftBeerPi listen port (default 5599)")
    parser.add_argument("--mac", dest="mac_flag", help="Thermometer MAC address")
    parser.add_argument("--host", dest="host_flag", help="CraftBeerPi listen host")
    parser.add_argument("--port", dest="port_flag", type=int, help="CraftBeerPi listen port")
    parser.add_argument(
        "--force-legacy",
        action="store_true",
        help=(
            "Once at startup, power-cycle the adapter and disable LE Secure "
            "Connections. Disrupts other BLE devices. Not repeated on reconnect."
        ),
    )
    parser.add_argument(
        "--unpair",
        action="store_true",
        help="Once at startup, remove the BlueZ device object before connecting.",
    )
    args = parser.parse_args(argv)

    def _one_mac(raw, label):
        try:
            return validate_mac(raw)
        except ValueError as exc:
            parser.error("%s: %s" % (label, exc))

    positional = _one_mac(args.mac, "MAC") if args.mac else None
    flagged = _one_mac(args.mac_flag, "--mac") if args.mac_flag else None
    if positional and flagged and positional != flagged:
        parser.error("--mac and the positional MAC do not match")
    mac = flagged or positional
    if not mac:
        parser.error(
            "MAC address is required (first argument or --mac). "
            "%s is only a placeholder and is not accepted." % PLACEHOLDER_MAC
        )

    host = args.host_flag or args.host or "127.0.0.1"
    if args.host_flag and args.host and args.host_flag != args.host:
        parser.error("--host and the positional host do not match")
    host = str(host).strip()
    if not host:
        parser.error("host must not be empty")

    if args.port_flag is not None:
        port = args.port_flag
    elif args.port is not None:
        port = args.port
    else:
        port = 5599
    if args.port_flag is not None and args.port is not None and args.port_flag != args.port:
        parser.error("--port and the positional port do not match")
    if port < 1 or port > 65535:
        parser.error("port must be between 1 and 65535")

    return argparse.Namespace(
        mac=mac,
        host=host,
        port=int(port),
        force_legacy=bool(args.force_legacy),
        unpair=bool(args.unpair),
    )


async def amain(args):
    configure_push_target(args.host, args.port, args.mac)
    _install_stop(asyncio.get_running_loop())
    start_push_writer()
    try:
        log_banner(args)
        await reconnect_loop(args.mac, args.force_legacy, args.unpair)
    finally:
        await stop_push_writer()


def main(argv=None):
    """Console script entry point for brewvision-collector."""
    argv = list(sys.argv[1:] if argv is None else argv)
    from .service import run_cli, service_requested

    if service_requested(argv):
        raise SystemExit(run_cli(argv))
    args = parse_args(argv)
    configure_push_target(args.host, args.port, args.mac)
    _require_ble()
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        log("\nStopped by user.")
    finally:
        close_push_sock()


if __name__ == "__main__":
    main()
