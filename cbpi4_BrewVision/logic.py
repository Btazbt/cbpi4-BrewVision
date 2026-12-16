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
"""Pure BrewVision checks shared by the plugin and the collector.

No Bluetooth, CraftBeerPi, or network imports. Safe to unit-test on Python 3.8+.
"""
from __future__ import annotations

import re

TEMP_MIN_C = -5.0
TEMP_MAX_C = 110.0
STALE_TIMEOUT_DEFAULT = 20.0
BACKOFF_MIN = 2.0
BACKOFF_MAX = 30.0
PLACEHOLDER_MAC = "##:##:##:##:##:##"

_MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def normalize_mac(mac) -> str:
    if mac is None:
        return ""
    return str(mac).strip().upper().replace("-", ":")


def validate_mac(mac) -> str:
    """Return a normalized MAC, or raise ValueError.

    ``##:##:##:##:##:##`` is documentation only and is rejected, as is an empty
    value. Callers must pass the thermometer's real address.
    """
    norm = normalize_mac(mac)
    if not norm or norm == PLACEHOLDER_MAC:
        raise ValueError(
            "A real BrewVision MAC address is required. "
            "%s is only a placeholder, not a device address. "
            "Pass the thermometer MAC as a CLI argument or set MAC Address "
            "on the sensor." % PLACEHOLDER_MAC
        )
    if not _MAC_RE.match(norm):
        raise ValueError(
            "Invalid MAC address %r. Expected six hex bytes, for example "
            "AA:BB:CC:DD:EE:FF." % (mac,)
        )
    return norm


def macs_match(expected, incoming) -> bool:
    """True when both sides are the same real MAC address."""
    try:
        exp = validate_mac(expected)
    except ValueError:
        return False
    return normalize_mac(incoming) == exp


def as_float(value, default):
    try:
        if value is None or value == "":
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def temp_in_range(temp_c) -> bool:
    """Accept only physically plausible probe readings, inclusive."""
    if isinstance(temp_c, bool):
        return False
    try:
        value = float(temp_c)
    except (TypeError, ValueError):
        return False
    # NaN compares false with everything, but reject it explicitly.
    if value != value:
        return False
    return TEMP_MIN_C <= value <= TEMP_MAX_C


def accepted_temp_c(value):
    """Return a float in range, or None when the sample must be ignored."""
    if isinstance(value, bool) or not temp_in_range(value):
        return None
    return float(value)


def decode_temp_c(data):
    """Decode a BrewVision ffa4 payload to Celsius, or None if unusable.

    The device sends ``degrees`` in the first byte and ``tenths`` in the second.
    Values outside -5°C..110°C are treated as corrupt and dropped.
    """
    if data is None:
        return None
    try:
        if len(data) < 2:
            return None
        temp_c = float(data[0]) + float(data[1]) / 10.0
    except (TypeError, ValueError, IndexError):
        return None
    if not temp_in_range(temp_c):
        return None
    return temp_c


def should_publish(now, last_push, interval) -> bool:
    gap = as_float(interval, 0.0)
    if gap < 0:
        gap = 0.0
    try:
        elapsed = float(now) - float(last_push)
    except (TypeError, ValueError):
        return True
    return elapsed >= gap


def next_backoff(current, healthy, minimum=BACKOFF_MIN, maximum=BACKOFF_MAX):
    """Next delay after an attempt. Healthy sessions snap back to ``minimum``."""
    if healthy:
        return float(minimum)
    try:
        cur = float(current)
    except (TypeError, ValueError):
        cur = float(minimum)
    if cur < float(minimum):
        cur = float(minimum)
    nxt = cur * 2.0
    if nxt > float(maximum):
        return float(maximum)
    return nxt


def plan_retry(current, healthy, minimum=BACKOFF_MIN, maximum=BACKOFF_MAX):
    """Return ``(sleep_seconds, delay_after_sleep)``.

    A healthy session (one that delivered a temperature) reconnects after
    ``minimum`` seconds. A failed attempt waits the current delay, then the
    following wait doubles up to ``maximum``.
    """
    if healthy:
        return float(minimum), float(minimum)
    try:
        sleep_for = float(current)
    except (TypeError, ValueError):
        sleep_for = float(minimum)
    if sleep_for < float(minimum):
        sleep_for = float(minimum)
    if sleep_for > float(maximum):
        sleep_for = float(maximum)
    return sleep_for, next_backoff(sleep_for, False, minimum, maximum)


class ReadingState:
    """Tracks when the last valid temperature arrived."""

    def __init__(self):
        self.last_reading = None
        self.stale = False
        self.awaiting_first = True

    def arm(self, now):
        """Start the silence clock before any sample, so a dead collector cannot leave 0 frozen."""
        if self.awaiting_first and self.last_reading is None:
            self.last_reading = float(now)

    def mark_fresh(self, now):
        self.last_reading = float(now)
        self.stale = False
        self.awaiting_first = False

    def clear_if_stale(self, now, timeout) -> bool:
        """Return True once when ``timeout`` seconds have passed with no sample.

        ``timeout`` <= 0 disables the watchdog. The flag stays set until a new
        sample is marked fresh, so the caller clears the published value once.
        """
        limit = as_float(timeout, 0.0)
        if limit <= 0 or self.last_reading is None or self.stale:
            return False
        try:
            age = float(now) - self.last_reading
        except (TypeError, ValueError):
            return False
        if age < limit:
            return False
        self.stale = True
        return True


def note_fresh_reading(state, now, interval, last_push):
    """Record a valid sample. Return ``(should_push, new_last_push)``.

    The first sample and the first sample after a stale clear are published
    immediately. Later samples honor ``interval``.
    """
    recovered = state.stale or state.awaiting_first or state.last_reading is None
    state.mark_fresh(now)
    if not recovered and not should_publish(now, last_push, interval):
        return False, last_push
    return True, float(now)


def ingest_temp(state, temp_value, now, interval, last_push):
    """Validate one sample and update freshness.

    Returns ``(celsius or None, should_push, last_push)``. Samples outside
    -5°C..110°C are ignored and do not refresh the stale timer.
    """
    temp_c = accepted_temp_c(temp_value)
    if temp_c is None:
        return None, False, last_push
    publish, last_push = note_fresh_reading(state, now, interval, last_push)
    return temp_c, publish, last_push


class BatteryState:
    """Battery percent. ``value`` stays None until a real reading arrives."""

    def __init__(self):
        self.value = None
        self.last_push = 0.0

    def consider(self, level, now, interval) -> str:
        """Return ``push``, ``throttled``, or ``invalid``.

        The stored value updates for every valid reading, including 0%. Pushes
        are throttled to ``interval`` seconds after the first one.
        """
        parsed = _parse_percent(level)
        if parsed is None:
            return "invalid"
        first = self.value is None
        self.value = parsed
        if not first and not should_publish(now, self.last_push, interval):
            return "throttled"
        try:
            self.last_push = float(now)
        except (TypeError, ValueError):
            self.last_push = 0.0
        return "push"


def _parse_percent(level):
    if isinstance(level, bool):
        return None
    if isinstance(level, (int, float)):
        if isinstance(level, float) and not float(level).is_integer():
            return None
        parsed = int(level)
    elif isinstance(level, str):
        text = level.strip()
        if not text.isdigit():
            return None
        parsed = int(text)
    else:
        return None
    if parsed < 0 or parsed > 100:
        return None
    return parsed
