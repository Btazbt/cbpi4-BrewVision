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
"""Collector process and listener-data status.

No CraftBeerPi import and no Bluetooth import. The plugin sensors call
these helpers and push ``1`` or ``0`` into the CraftBeerPi UI.

There is no controller.py. The process check looks for the collector
command line (``brewvision-collector`` or ``brewvision_collector.py``),
including when that process runs as root or from another virtualenv.
"""

import os
import re

# Values shown in the CraftBeerPi sensor table and dashboard.
# Integers, never strings: stock cbpi4gui formats the value as a number,
# and a text payload blanks Hardware -> Sensors.
PROCESS_RUNNING = 1
PROCESS_NOT_RUNNING = 0
DATA_RECEIVED = 1
DATA_NO_DATA = 0

DEFAULT_DATA_TIMEOUT_S = 60
DEFAULT_CHECK_INTERVAL_S = 5

# python, python3, python3.11 — basename only, so the venv path is ignored.
_PYTHON_BASENAME = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")

# Wrappers that exec the collector. The collector name still has to appear;
# these only distinguish ``sudo brewvision-collector`` from an editor that
# happens to have that filename as an argument.
_LAUNCHERS = {
    "sudo",
    "nohup",
    "env",
    "nice",
    "stdbuf",
    "ionice",
    "setsid",
    "timeout",
    "command",
}


def _basenames(cmdline):
    """Argv tokens from a /proc cmdline (NUL-separated) or a spaced copy."""
    if cmdline is None:
        return []
    if isinstance(cmdline, bytes):
        cmdline = cmdline.decode("utf-8", "replace")
    text = str(cmdline).replace("\x00", " ").replace("\\", "/")
    names = []
    for token in text.split():
        base = token.rstrip("/").split("/")[-1].lower()
        if base:
            names.append(base)
    return names


def cmdline_is_collector(cmdline):
    """True when this command line is the BrewVision collector.

    Matches the program name, not the owner and not the interpreter path:

    * ``brewvision-collector`` as the program (console script, including
      under sudo or another venv; the interpreter path is ignored)
    * ``python* brewvision_collector.py`` (root wrapper)
    * ``python* -m cbpi4_BrewVision.collector``

    An editor opened on those filenames does not count. ``brewvision-scan``
    does not match.
    """
    names = _basenames(cmdline)
    has_python = any(_PYTHON_BASENAME.match(name) for name in names)
    launched = has_python or any(name in _LAUNCHERS for name in names)
    for index, name in enumerate(names):
        if name == "brewvision-collector" and (index == 0 or launched):
            return True
    if not has_python:
        return False
    if any(name == "brewvision_collector.py" for name in names):
        return True
    if any(name == "cbpi4_brewvision.collector" for name in names):
        return True
    return False


def iter_cmdlines(proc_root="/proc"):
    """Yield command lines from ``proc_root/<pid>/cmdline``.

    ``/proc/<pid>/cmdline`` is world-readable on Linux, so a collector
    started with sudo is visible to the CraftBeerPi user. Unreadable
    or empty entries are skipped.
    """
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return
    for name in entries:
        if not name.isdigit():
            continue
        path = os.path.join(proc_root, name, "cmdline")
        try:
            handle = open(path, "rb")
        except OSError:
            continue
        try:
            data = handle.read()
        except OSError:
            continue
        finally:
            handle.close()
        if not data:
            continue
        yield data.replace(b"\x00", b" ").decode("utf-8", "replace")


def collector_process_running(proc_root="/proc"):
    """True when any process command line is the BrewVision collector."""
    for cmdline in iter_cmdlines(proc_root):
        if cmdline_is_collector(cmdline):
            return True
    return False


def process_label(running):
    """``1`` when the collector process is running, else ``0``."""
    if running:
        return PROCESS_RUNNING
    return PROCESS_NOT_RUNNING


def positive_seconds(value, default):
    """Parse a sensor property as seconds. Blank or junk uses ``default``.

    Values below 1 are raised to 1 so a 0 does not spin the check loop
    or flap the data status on the same timestamp.
    """
    try:
        if value is None or value == "":
            number = float(default)
        else:
            number = float(value)
    except (TypeError, ValueError):
        number = float(default)
    if number < 1:
        return 1.0
    return number


def data_label(last_line_at, now, timeout_s):
    """``1`` when a line arrived within ``timeout_s`` seconds, else ``0``.

    ``last_line_at`` and ``now`` are monotonic timestamps. ``None`` means
    the listener has not seen a line yet.
    """
    if last_line_at is None or now is None:
        return DATA_NO_DATA
    timeout = positive_seconds(timeout_s, DEFAULT_DATA_TIMEOUT_S)
    try:
        age = float(now) - float(last_line_at)
    except (TypeError, ValueError):
        return DATA_NO_DATA
    if age <= timeout:
        return DATA_RECEIVED
    return DATA_NO_DATA
