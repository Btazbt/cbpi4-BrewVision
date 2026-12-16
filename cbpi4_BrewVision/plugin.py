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
"""
from __future__ import annotations

import asyncio
import logging

from cbpi.api import *
from cbpi.api.base import CBPiBase

from .hub import _SERVERS, _Hub, _hub, acquire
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

logger = logging.getLogger(__name__)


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


def setup(cbpi: CBPiBase):
    cbpi.plugin.register("BrewVision", BrewVisionSensor)
    cbpi.plugin.register("BrewVision Battery", BrewVisionBattery)
