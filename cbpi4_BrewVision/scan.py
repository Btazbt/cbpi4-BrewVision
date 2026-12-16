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
BrewVision MAC / temperature scanner.

Run this on the Raspberry Pi to verify a known BrewVision address before
configuring the CraftBeerPi sensor. The MAC argument is required.
``##:##:##:##:##:##`` is a placeholder, not a device.

Requires: bleak
  pip install "cbpi4-BrewVision[collector]"

Usage:
    brewvision-scan ##:##:##:##:##:##
"""
from __future__ import annotations

import asyncio
import sys

from .logic import decode_temp_c, validate_mac

TEMP_CHAR_UUID = "0000ffa4-0000-1000-8000-00805f9b34fb"
BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"


def c_to_f(c):
    return c * 9.0 / 5.0 + 32.0


def notification_handler(sender, data):
    temp_c = decode_temp_c(data)
    if temp_c is None:
        raw = bytes(data).hex() if data else ""
        print("  Ignored reading (raw: %s)" % raw)
        return
    print(
        "  Notification -> %.1f °C  /  %.1f °F   (raw: %s)"
        % (temp_c, c_to_f(temp_c), bytes(data).hex())
    )


async def run(mac):
    from bleak import BleakClient

    print("Connecting to BrewVision (%s) ..." % mac)
    print("(Make sure the device is powered on)")

    async with BleakClient(mac, timeout=20.0) as client:
        print("Connected!")

        try:
            batt = await client.read_gatt_char(BATTERY_CHAR_UUID)
            print("Battery: %s%%" % batt[0])
        except Exception as exc:
            print("Battery read failed: %s" % exc)

        await client.start_notify(TEMP_CHAR_UUID, notification_handler)
        print("Listening for temperature notifications (Ctrl+C to stop)...\n")

        try:
            data = await client.read_gatt_char(TEMP_CHAR_UUID)
            temp_c = decode_temp_c(data)
            if temp_c is None:
                raw = bytes(data).hex() if data else ""
                print("  Initial read ignored (raw: %s)" % raw)
            else:
                print(
                    "  Initial read -> %.1f °C  /  %.1f °F   (raw: %s)"
                    % (temp_c, c_to_f(temp_c), bytes(data).hex())
                )
        except Exception as exc:
            print("Initial read failed: %s" % exc)

        while True:
            await asyncio.sleep(1)


def _die(message):
    print(message, file=sys.stderr)
    print("Usage: brewvision-scan ##:##:##:##:##:##", file=sys.stderr)
    raise SystemExit(2)


def main(argv=None):
    """Console script entry point for brewvision-scan."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _die("A real BrewVision MAC address is required.")
    try:
        mac = validate_mac(args[0])
    except ValueError as exc:
        _die("Error: %s" % exc)
    try:
        asyncio.run(run(mac))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
