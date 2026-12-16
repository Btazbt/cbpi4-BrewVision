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

This plugin does not open Bluetooth. brewvision_collector.py owns the
thermometer and pushes one JSON object per line:

    {"mac":"D0:B5:C2:AE:6B:3A","temp_c":25.4,"battery":86}

Default listen address is 127.0.0.1:5599.

There is no controller.py. Collector status is two sensors:

* BrewVision Collector Status — Running / Not running, from the process
  command line (works if the collector is root or in another venv).
* BrewVision Data Status — Received / No data, from the last line this
  listener accepted within Timeout seconds.

CraftBeerPi shows those strings in the sensor Value column (and on a
dashboard sensor widget). Sensor properties stay configuration inputs.
"""
import asyncio
import json
import logging
import time

from cbpi.api import *
from cbpi.api.base import CBPiBase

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

# One TCP server per (host, port). Sensors subscribe to it.
_SERVERS = {}


class _Hub:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.server = None
        self.subs = []
        self.starting = None
        # Monotonic time of the last non-empty line, or None.
        self.last_line_at = None
        self.lines_seen = 0

    async def ensure(self):
        if self.server is not None:
            return
        if self.starting is not None:
            await self.starting
            return
        self.starting = asyncio.get_event_loop().create_future()
        try:
            self.server = await asyncio.start_server(
                self._client, self.host, self.port
            )
            logger.info("BrewVision listening on %s:%s", self.host, self.port)
            self.starting.set_result(True)
        except Exception as e:
            logger.error("BrewVision listen failed %s:%s: %s", self.host, self.port, e)
            self.starting.set_result(False)
            self.starting = None
            raise

    def subscribe(self, fn):
        self.subs.append(fn)

    def unsubscribe(self, fn):
        if fn in self.subs:
            self.subs.remove(fn)

    async def _client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        logger.info("BrewVision collector connected %s", peer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                self.lines_seen += 1
                # Any non-empty line counts as data, even if it is not JSON.
                if line.strip():
                    self.last_line_at = time.monotonic()
                try:
                    msg = json.loads(line.decode().strip())
                except Exception:
                    continue
                for fn in list(self.subs):
                    try:
                        await fn(msg)
                    except Exception as e:
                        logger.warning("BrewVision subscriber: %s", e)
        except Exception as e:
            logger.info("BrewVision collector closed: %s", e)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("BrewVision collector disconnected")


async def _push(sensor, value):
    """Call CBPi push_update. Stock CBPi's method is synchronous."""
    pushed = sensor.push_update(value)
    if asyncio.iscoroutine(pushed):
        await pushed


def _hub(host, port):
    key = (host, int(port))
    if key not in _SERVERS:
        _SERVERS[key] = _Hub(*key)
    return _SERVERS[key]


@parameters([
    Property.Text(label="MAC Address", configurable=True, description="Only accept this thermometer. Blank accepts any."),
    Property.Text(label="Listen Host", configurable=True, default_value="127.0.0.1", description="Address the collector connects to"),
    Property.Number(label="Listen Port", configurable=True, default_value=5599, description="Port the collector connects to"),
    Property.Select(label="Unit", options=["F", "C"], description="Temperature unit (default F)"),
    Property.Number(label="Offset", configurable=True, default_value=0, description="Added after unit conversion"),
    Property.Number(label="Interval", configurable=True, default_value=2, description="Minimum seconds between CBPi updates"),
])
class BrewVisionSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super(BrewVisionSensor, self).__init__(cbpi, id, props)
        self.value = 0.0
        self.mac = str(self.props.get("MAC Address", "") or "").upper().replace("-", ":")
        self.host = str(self.props.get("Listen Host", "127.0.0.1") or "127.0.0.1")
        self.port = int(float(self.props.get("Listen Port", 5599) or 5599))
        self.unit = self.props.get("Unit", "F") or "F"
        self.offset = float(self.props.get("Offset", 0) or 0)
        self.interval = float(self.props.get("Interval", 2) or 2)
        self.running = False
        self._last_push = 0.0
        self._hub = None

    def get_unit(self):
        return "°F" if self.unit == "F" else "°C"

    def _convert(self, temp_c):
        if self.unit == "F":
            return round(temp_c * 9.0 / 5.0 + 32.0 + self.offset, 2)
        return round(temp_c + self.offset, 2)

    async def _on_msg(self, msg):
        mac = str(msg.get("mac", "")).upper()
        if self.mac and mac and mac != self.mac:
            return
        if "temp_c" not in msg:
            return
        self.value = self._convert(float(msg["temp_c"]))
        now = asyncio.get_event_loop().time()
        if now - self._last_push < self.interval:
            return
        self._last_push = now
        logger.info("BrewVision %s -> %s %s", mac or self.mac, self.value, self.get_unit())
        await _push(self, self.value)

    async def start(self):
        self.running = True
        self._hub = _hub(self.host, self.port)
        self._hub.subscribe(self._on_msg)
        try:
            await self._hub.ensure()
        except Exception:
            logger.error("BrewVision sensor cannot listen. Is the port already in use?")

    async def stop(self):
        self.running = False
        if self._hub:
            self._hub.unsubscribe(self._on_msg)

    def get_state(self):
        return dict(value=self.value)


@parameters([
    Property.Text(label="MAC Address", configurable=True, description="Only accept this thermometer. Blank accepts any."),
    Property.Text(label="Listen Host", configurable=True, default_value="127.0.0.1"),
    Property.Number(label="Listen Port", configurable=True, default_value=5599),
    Property.Number(label="Interval", configurable=True, default_value=30, description="Minimum seconds between battery updates"),
])
class BrewVisionBattery(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super(BrewVisionBattery, self).__init__(cbpi, id, props)
        self.value = 0
        self.mac = str(self.props.get("MAC Address", "") or "").upper().replace("-", ":")
        self.host = str(self.props.get("Listen Host", "127.0.0.1") or "127.0.0.1")
        self.port = int(float(self.props.get("Listen Port", 5599) or 5599))
        self.interval = float(self.props.get("Interval", 30) or 30)
        self._last_push = 0.0
        self._hub = None

    def get_unit(self):
        return "%"

    async def _on_msg(self, msg):
        mac = str(msg.get("mac", "")).upper()
        if self.mac and mac and mac != self.mac:
            return
        if "battery" not in msg:
            return
        val = int(msg["battery"])
        now = asyncio.get_event_loop().time()
        if val == self.value and now - self._last_push < self.interval:
            return
        if now - self._last_push < self.interval and self.value:
            return
        self.value = val
        self._last_push = now
        await _push(self, self.value)

    async def start(self):
        self._hub = _hub(self.host, self.port)
        self._hub.subscribe(self._on_msg)
        try:
            await self._hub.ensure()
        except Exception:
            logger.error("BrewVision battery cannot listen. Is the port already in use?")

    async def stop(self):
        if self._hub:
            self._hub.unsubscribe(self._on_msg)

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
    """Push a short status string. Properties on the subclass stay inputs."""

    title = "BrewVision"
    stopped_message = "Not running"
    running_message = "Running"

    def __init__(self, cbpi, id, props):
        super(_StatusSensor, self).__init__(cbpi, id, props)
        self.value = ""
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
    """Running when brewvision-collector is on a process command line."""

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
        description="Seconds without a line before the value becomes No data (default 60)",
    ),
    Property.Number(
        label="Interval",
        configurable=True,
        default_value=DEFAULT_CHECK_INTERVAL_S,
        description="Seconds between checks (default 5)",
    ),
])
class BrewVisionDataStatus(_StatusSensor):
    """Received when this listener got a line within Timeout seconds."""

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


def setup(cbpi: CBPiBase):
    cbpi.plugin.register("BrewVision", BrewVisionSensor)
    cbpi.plugin.register("BrewVision Battery", BrewVisionBattery)
    cbpi.plugin.register("BrewVision Collector Status", BrewVisionCollectorStatus)
    cbpi.plugin.register("BrewVision Data Status", BrewVisionDataStatus)
