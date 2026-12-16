# -*- coding: utf-8 -*-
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
CraftBeerPi listener for BrewVision.

This plugin does not open Bluetooth. ``brewvision-collector`` owns the
thermometer and pushes one JSON object per line:

    {"mac":"##:##:##:##:##:##","temp_c":25.4,"battery":86}

``##:##:##:##:##:##`` is a placeholder. The sensor requires the thermometer's
real MAC address. Default listen address is 127.0.0.1:5599.

There is no controller.py. Collector status is two sensors:

* BrewVision Collector Status — 1 when the collector process is running,
  0 when it is not (works if the collector is root or in another venv).
* BrewVision Data Status — 1 when this listener accepted a line within
  Timeout seconds, 0 when it has not.

CraftBeerPi shows those numbers in the sensor Value column (and on a
dashboard sensor widget). The values are numbers, never text: stock
cbpi4gui formats sensor values as numbers. Sensor properties stay
configuration inputs. Toasts on a change stay human-readable sentences.

On Linux, startup can install ``brewvision-collector`` as a systemd service.
That work runs off the event loop. A missing systemd or a sudo password is
logged and does not stop CraftBeerPi.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from functools import partial

from cbpi.api import *
from cbpi.api import CBPiExtension, on_startup
from cbpi.api.base import CBPiBase

from .hub import _SERVERS, _Hub, _hub, acquire
from .service import DEFAULT_HOST, DEFAULT_PORT, install_service
from .logic import (
    STALE_TIMEOUT_DEFAULT,
    TEMP_MAX_C,
    TEMP_MIN_C,
    BatteryState,
    ReadingState,
    as_float,
    ingest_temp,
    macs_match,
    normalize_mac,
    validate_mac,
)
from .status import (
    DATA_RECEIVED,
    DEFAULT_CHECK_INTERVAL_S,
    DEFAULT_DATA_TIMEOUT_S,
    PROCESS_RUNNING,
    collector_process_running,
    data_label,
    positive_seconds,
    process_label,
)

logger = logging.getLogger(__name__)

# Global CraftBeerPi settings. Added on startup when they are not already there.
# Auto-install defaults to on.
MAC_SETTING = "brewvision_mac"
AUTO_SETTING = "brewvision_auto_install_service"
SETTINGS_SOURCE = "cbpi4-BrewVision"
_AUTO_OFF = {"no", "false", "off", "0"}
_SERVICE = None


async def _push(sensor, value):
    """Update CraftBeerPi. Stock CBPi's ``push_update`` is synchronous."""
    pushed = sensor.push_update(value)
    if asyncio.iscoroutine(pushed):
        await pushed


def _listen_port(props, default=5599):
    return int(as_float(props.get("Listen Port", default), default))


def _require_mac(props):
    raw = props.get("MAC Address", "")
    try:
        return validate_mac(raw), None
    except ValueError as exc:
        return "", str(exc)


@parameters([
    Property.Text(
        label="MAC Address",
        configurable=True,
        description=(
            "Required thermometer MAC, for example AA:BB:CC:DD:EE:FF. "
            "The placeholder ##:##:##:##:##:## is rejected."
        ),
    ),
    Property.Text(
        label="Listen Host",
        configurable=True,
        default_value="127.0.0.1",
        description=(
            "Address the collector connects to. 127.0.0.1 accepts only this "
            "machine. 0.0.0.0 has no authentication."
        ),
    ),
    Property.Number(label="Listen Port", configurable=True, default_value=5599, description="Port the collector connects to"),
    Property.Select(label="Unit", options=["F", "C"], description="Temperature unit (default F)"),
    Property.Number(label="Offset", configurable=True, default_value=0, description="Added after unit conversion"),
    Property.Number(label="Interval", configurable=True, default_value=2, description="Minimum seconds between CBPi updates"),
    Property.Number(
        label="Stale Timeout",
        configurable=True,
        default_value=STALE_TIMEOUT_DEFAULT,
        description=(
            "Seconds without a valid reading before the value is cleared. "
            "Default 20 (use 15-30). 0 disables."
        ),
    ),
])
class BrewVisionSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super(BrewVisionSensor, self).__init__(cbpi, id, props)
        self.value = 0.0
        self.mac, self._config_error = _require_mac(self.props)
        self.host = str(self.props.get("Listen Host", "127.0.0.1") or "127.0.0.1").strip()
        self.port = _listen_port(self.props, 5599)
        self.unit = self.props.get("Unit", "F") or "F"
        self.offset = as_float(self.props.get("Offset", 0), 0)
        self.interval = as_float(self.props.get("Interval", 2), 2)
        self.stale_timeout = as_float(
            self.props.get("Stale Timeout", STALE_TIMEOUT_DEFAULT),
            STALE_TIMEOUT_DEFAULT,
        )
        self.running = False
        self._last_push = 0.0
        self._fresh = ReadingState()
        self._hub = None
        self._watchdog = None

    def get_unit(self):
        return "°F" if self.unit == "F" else "°C"

    def _convert(self, temp_c):
        if self.unit == "F":
            return round(temp_c * 9.0 / 5.0 + 32.0 + self.offset, 2)
        return round(temp_c + self.offset, 2)

    async def _on_msg(self, msg):
        if not isinstance(msg, dict):
            return
        if not macs_match(self.mac, msg.get("mac", "")):
            return
        if "temp_c" not in msg:
            return
        now = asyncio.get_running_loop().time()
        temp_c, publish, self._last_push = ingest_temp(
            self._fresh, msg.get("temp_c"), now, self.interval, self._last_push
        )
        if temp_c is None:
            logger.warning(
                "BrewVision rejected temperature %r (allowed %.0f to %.0f C)",
                msg.get("temp_c"),
                TEMP_MIN_C,
                TEMP_MAX_C,
            )
            return
        self.value = self._convert(temp_c)
        if not publish:
            return
        shown = normalize_mac(msg.get("mac", "")) or self.mac
        logger.debug("BrewVision %s -> %s %s", shown, self.value, self.get_unit())
        await _push(self, self.value)

    async def _watchdog_loop(self):
        try:
            while self.running:
                await asyncio.sleep(1.0)
                if not self.running:
                    break
                now = asyncio.get_running_loop().time()
                if not self._fresh.clear_if_stale(now, self.stale_timeout):
                    continue
                self.value = None
                logger.warning(
                    "BrewVision %s stale after %.0fs with no valid reading; clearing value",
                    self.mac,
                    self.stale_timeout,
                )
                try:
                    await _push(self, None)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("BrewVision stale clear failed: %s", exc)
        except asyncio.CancelledError:
            return

    async def start(self):
        if self._config_error:
            logger.error("BrewVision sensor disabled: %s", self._config_error)
            return
        self.running = True
        try:
            self._hub = await acquire(self.host, self.port, self._on_msg)
        except Exception:
            self.running = False
            logger.error(
                "BrewVision sensor cannot listen on %s:%s. Is the port already in use?",
                self.host,
                self.port,
            )
            return
        logger.info(
            "BrewVision sensor listening for %s on %s:%s",
            self.mac,
            self.host,
            self.port,
        )
        self._fresh.arm(asyncio.get_running_loop().time())
        self._watchdog = asyncio.get_running_loop().create_task(self._watchdog_loop())

    async def stop(self):
        self.running = False
        task = self._watchdog
        self._watchdog = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._hub is not None:
            await self._hub.release(self._on_msg)

    def get_state(self):
        return dict(value=self.value)


@parameters([
    Property.Text(
        label="MAC Address",
        configurable=True,
        description=(
            "Required thermometer MAC, for example AA:BB:CC:DD:EE:FF. "
            "The placeholder ##:##:##:##:##:## is rejected."
        ),
    ),
    Property.Text(
        label="Listen Host",
        configurable=True,
        default_value="127.0.0.1",
        description=(
            "Address the collector connects to. 127.0.0.1 accepts only this "
            "machine. 0.0.0.0 has no authentication."
        ),
    ),
    Property.Number(label="Listen Port", configurable=True, default_value=5599),
    Property.Number(label="Interval", configurable=True, default_value=30, description="Minimum seconds between battery updates"),
])
class BrewVisionBattery(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super(BrewVisionBattery, self).__init__(cbpi, id, props)
        # None until the collector reports a percentage. 0 would look like a dead battery.
        self.value = None
        self.mac, self._config_error = _require_mac(self.props)
        self.host = str(self.props.get("Listen Host", "127.0.0.1") or "127.0.0.1").strip()
        self.port = _listen_port(self.props, 5599)
        self.interval = as_float(self.props.get("Interval", 30), 30)
        self._battery = BatteryState()
        self._hub = None

    def get_unit(self):
        return "%"

    async def _on_msg(self, msg):
        if not isinstance(msg, dict):
            return
        if not macs_match(self.mac, msg.get("mac", "")):
            return
        if "battery" not in msg:
            return
        now = asyncio.get_running_loop().time()
        action = self._battery.consider(msg.get("battery"), now, self.interval)
        if action == "invalid":
            logger.warning("BrewVision rejected battery value %r", msg.get("battery"))
            return
        self.value = self._battery.value
        if action != "push":
            return
        await _push(self, self.value)

    async def start(self):
        if self._config_error:
            logger.error("BrewVision battery disabled: %s", self._config_error)
            return
        try:
            self._hub = await acquire(self.host, self.port, self._on_msg)
        except Exception:
            logger.error(
                "BrewVision battery cannot listen on %s:%s. Is the port already in use?",
                self.host,
                self.port,
            )
            return
        logger.info(
            "BrewVision battery listening for %s on %s:%s",
            self.mac,
            self.host,
            self.port,
        )

    async def stop(self):
        if self._hub is not None:
            await self._hub.release(self._on_msg)

    def get_state(self):
        return dict(value=self.value)


def _notify(cbpi, title, message, good):
    """Toast a transition. Missing CraftBeerPi notifications are ignored."""
    if cbpi is None:
        return
    notify = getattr(cbpi, "notify", None)
    if not callable(notify):
        return
    try:
        from cbpi.api.dataclasses import NotificationType
    except Exception:
        logger.warning("BrewVision notification skipped; cbpi notifications unavailable")
        return
    kind = NotificationType.SUCCESS if good else NotificationType.WARNING
    try:
        notify(title, message, kind)
    except Exception as exc:
        logger.warning("BrewVision notification failed: %s", exc)


class _StatusSensor(CBPiSensor):
    """Push 1 or 0. Properties on the subclass stay inputs.

    Stock CraftBeerPi formats sensor values as numbers. A text value
    blanks Hardware -> Sensors, so ``value`` is always an int, including
    before the first check. Change toasts use the message strings below.
    """

    title = "BrewVision"
    stopped_message = "Not running"
    running_message = "Running"

    def __init__(self, cbpi, id, props):
        super(_StatusSensor, self).__init__(cbpi, id, props)
        self.value = 0
        self._announced = False
        self.interval = positive_seconds(
            self.props.get("Interval", DEFAULT_CHECK_INTERVAL_S),
            DEFAULT_CHECK_INTERVAL_S,
        )

    def get_unit(self):
        return ""

    def get_state(self):
        return dict(value=self.value)

    def _good(self, label):
        return False

    async def _emit(self, label):
        changed = self._announced and label != self.value
        first = not self._announced
        self.value = label
        if first or changed:
            logger.info("%s -> %s", self.title, label)
        await _push(self, self.value)
        if changed:
            if self._good(label):
                message = self.running_message
            else:
                message = self.stopped_message
            _notify(self.cbpi, self.title, message, self._good(label))
        self._announced = True

    async def stop(self):
        self.running = False


@parameters([
    Property.Number(
        label="Interval",
        configurable=True,
        default_value=DEFAULT_CHECK_INTERVAL_S,
        description="Seconds between process checks (default 5)",
    ),
])
class BrewVisionCollectorStatus(_StatusSensor):
    """1 when brewvision-collector is on a process command line, else 0."""

    title = "BrewVision collector"
    running_message = "Collector is running"
    stopped_message = "Collector is not running"

    def _good(self, label):
        return label == PROCESS_RUNNING

    async def run(self):
        while self.running:
            try:
                await self._emit(process_label(collector_process_running()))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("BrewVision process check failed: %s", exc)
            await asyncio.sleep(self.interval)


@parameters([
    Property.Text(
        label="Listen Host",
        configurable=True,
        default_value="127.0.0.1",
        description="Same address as the BrewVision temperature sensor",
    ),
    Property.Number(
        label="Listen Port",
        configurable=True,
        default_value=5599,
        description="Same port as the BrewVision temperature sensor",
    ),
    Property.Number(
        label="Timeout",
        configurable=True,
        default_value=DEFAULT_DATA_TIMEOUT_S,
        description="Seconds without a line before the value becomes 0 (default 60)",
    ),
    Property.Number(
        label="Interval",
        configurable=True,
        default_value=DEFAULT_CHECK_INTERVAL_S,
        description="Seconds between checks (default 5)",
    ),
])
class BrewVisionDataStatus(_StatusSensor):
    """1 when this listener got a line within Timeout seconds, else 0."""

    title = "BrewVision data"
    running_message = "Data is being received"
    stopped_message = "No data received"

    def __init__(self, cbpi, id, props):
        super(BrewVisionDataStatus, self).__init__(cbpi, id, props)
        self.host = str(self.props.get("Listen Host", "127.0.0.1") or "127.0.0.1")
        self.port = int(float(self.props.get("Listen Port", 5599) or 5599))
        self.timeout = positive_seconds(
            self.props.get("Timeout", DEFAULT_DATA_TIMEOUT_S),
            DEFAULT_DATA_TIMEOUT_S,
        )
        self._hub = None

    def _good(self, label):
        return label == DATA_RECEIVED

    async def start(self):
        self._hub = _hub(self.host, self.port)
        try:
            await self._hub.ensure()
        except Exception:
            logger.error("BrewVision data status cannot listen. Is the port already in use?")

    async def run(self):
        while self.running:
            try:
                last = None if self._hub is None else self._hub.last_line_at
                await self._emit(data_label(last, time.monotonic(), self.timeout))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("BrewVision data check failed: %s", exc)
            await asyncio.sleep(self.interval)


def _prop(props, key, default):
    if props is None:
        return default
    getter = getattr(props, "get", None)
    if not callable(getter):
        return default
    try:
        value = getter(key, default)
    except TypeError:
        value = getter(key)
    if value is None or value == "":
        return default
    return value


def _cache_value(cbpi, name):
    """Return ``(value, present)``. Present is False when the key was never added."""
    config = getattr(cbpi, "config", None)
    cache = getattr(config, "cache", None)
    if not isinstance(cache, dict) or name not in cache:
        return None, False
    item = cache[name]
    if isinstance(item, dict):
        return item.get("value"), True
    return getattr(item, "value", None), True


def _auto_enabled(value, present):
    """Missing setting means on. Only an explicit no/false/off/0 disables it."""
    if not present or value is None or value == "":
        return True
    return str(value).strip().lower() not in _AUTO_OFF


def _sensor_port(props):
    raw = _prop(props, "Listen Port", DEFAULT_PORT)
    try:
        port = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_PORT
    if port < 1 or port > 65535:
        return DEFAULT_PORT
    return port


def _sensor_targets(cbpi):
    """Valid thermometer endpoints from BrewVision sensors, temperature first."""
    sensor = getattr(cbpi, "sensor", None)
    data = getattr(sensor, "data", None) or []
    found = []
    for item in data:
        typ = getattr(item, "type", None)
        if typ == "BrewVision":
            rank = 0
        elif typ == "BrewVision Battery":
            rank = 1
        else:
            continue
        props = getattr(item, "props", None)
        try:
            mac = validate_mac(_prop(props, "MAC Address", ""))
        except ValueError:
            continue
        host = str(_prop(props, "Listen Host", DEFAULT_HOST) or DEFAULT_HOST).strip()
        if not host:
            host = DEFAULT_HOST
        found.append((rank, mac, host, _sensor_port(props)))
    found.sort(key=lambda row: row[0])
    return [(mac, host, port) for _rank, mac, host, port in found]


def resolve_collector_target(cbpi):
    """MAC, host, and port for the service, or None when auto-install should not run."""
    _auto_value, auto_present = _cache_value(cbpi, AUTO_SETTING)
    if not _auto_enabled(_auto_value, auto_present):
        logger.info("BrewVision collector service auto-install is off.")
        return None
    mac_value, mac_present = _cache_value(cbpi, MAC_SETTING)
    mac = None
    if mac_present and mac_value is not None and str(mac_value).strip():
        try:
            mac = validate_mac(mac_value)
        except ValueError as exc:
            logger.warning("BrewVision MAC setting is not usable: %s", exc)
    sensors = _sensor_targets(cbpi)
    if mac is None:
        if not sensors:
            logger.info(
                "BrewVision collector service not installed: no thermometer MAC is configured. "
                "Set %s or the MAC Address on the BrewVision sensor.",
                MAC_SETTING,
            )
            return None
        mac = sensors[0][0]
    matched = [item for item in sensors if item[0] == mac]
    if matched:
        host, port = matched[0][1], matched[0][2]
    elif sensors:
        host, port = sensors[0][1], sensors[0][2]
    else:
        host, port = DEFAULT_HOST, DEFAULT_PORT
    return mac, host, port


async def _call_maybe_async(func, *args, **kwargs):
    result = func(*args, **kwargs)
    if asyncio.iscoroutine(result):
        await result


class BrewVisionService(CBPiExtension):
    """Install the collector service after CraftBeerPi has loaded sensors.

    ``on_startup`` runs after sensor init and only schedules the work, so
    CraftBeerPi startup does not wait on sudo or systemctl.
    """

    def __init__(self, cbpi):
        global _SERVICE
        self.cbpi = cbpi
        self._task = None
        # When startup cannot be hooked, wait until sensor init has had a chance to run.
        self._delay = 0
        _SERVICE = self
        register = getattr(cbpi, "register", None)
        if not callable(register):
            self._delay = 5
            self.schedule()
            return
        try:
            register(self)
        except Exception as exc:
            logger.warning(
                "BrewVision could not register the collector service hook: %s",
                exc,
            )
            self._delay = 5
            self.schedule()

    def schedule(self):
        if self._task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            thread = threading.Thread(
                target=self._run_blocking,
                name="brewvision-collector-service",
                daemon=True,
            )
            thread.start()
            self._task = thread
            return
        self._task = loop.create_task(self._run(), name="brewvision-collector-service")

    @on_startup(name="BrewVision collector service", order=1000)
    async def ensure_collector_service(self):
        """Schedule installation and return. Startup does not wait for it."""
        self._delay = 0
        try:
            self.schedule()
        except Exception as exc:
            logger.warning("BrewVision collector service was not scheduled: %s", exc)

    async def _ensure_settings(self):
        config = getattr(self.cbpi, "config", None)
        cache = getattr(config, "cache", None)
        add = getattr(config, "add", None)
        if not isinstance(cache, dict) or not callable(add):
            return
        try:
            from cbpi.api.config import ConfigType
        except Exception as exc:
            logger.warning("BrewVision settings were not added: %s", exc)
            return
        if MAC_SETTING not in cache:
            await self._add_setting(
                add,
                MAC_SETTING,
                "",
                ConfigType.STRING,
                (
                    "Thermometer MAC address for the collector service, "
                    "for example AA:BB:CC:DD:EE:FF. Leave empty to use the "
                    "MAC on the BrewVision sensor."
                ),
                None,
            )
        if AUTO_SETTING not in cache:
            await self._add_setting(
                add,
                AUTO_SETTING,
                "Yes",
                ConfigType.SELECT,
                "Install the brewvision-collector systemd service when CraftBeerPi starts.",
                [
                    {"label": "Yes", "value": "Yes"},
                    {"label": "No", "value": "No"},
                ],
            )

    async def _add_setting(self, add, name, value, type, description, options):
        try:
            await _call_maybe_async(
                add,
                name,
                value,
                type,
                description,
                source=SETTINGS_SOURCE,
                options=options,
            )
        except TypeError:
            try:
                await _call_maybe_async(add, name, value, type, description, options)
            except Exception as exc:
                logger.warning("BrewVision could not add setting %s: %s", name, exc)
        except Exception as exc:
            logger.warning("BrewVision could not add setting %s: %s", name, exc)

    async def _resolve_target(self):
        await self._ensure_settings()
        return resolve_collector_target(self.cbpi)

    async def _run(self):
        try:
            # Let the startup hook return before any config or sudo work.
            # The delay is only for the fallback path that starts before sensors load.
            await asyncio.sleep(self._delay)
            target = await self._resolve_target()
            if target is None:
                return
            mac, host, port = target
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                partial(
                    install_service,
                    mac,
                    host,
                    port,
                    noninteractive=True,
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("BrewVision collector service was not installed: %s", exc)

    def _run_blocking(self):
        """No event loop. Use settings and sensors that are already loaded."""
        try:
            target = resolve_collector_target(self.cbpi)
            if target is None:
                return
            install_service(target[0], target[1], target[2], noninteractive=True)
        except Exception as exc:
            logger.warning("BrewVision collector service was not installed: %s", exc)


def setup(cbpi: CBPiBase):
    cbpi.plugin.register("BrewVision", BrewVisionSensor)
    cbpi.plugin.register("BrewVision Battery", BrewVisionBattery)
    cbpi.plugin.register("BrewVision Collector Status", BrewVisionCollectorStatus)
    cbpi.plugin.register("BrewVision Data Status", BrewVisionDataStatus)
    cbpi.plugin.register("BrewVision Service", BrewVisionService)
