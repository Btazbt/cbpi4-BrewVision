#!/usr/bin/env python3
"""
Standalone test script for the Blichmann BrewVision thermometer.
Run this on the Raspberry Pi to verify temperature reading before using the CBPi plugin.

Usage:
    python3 test_brewvision.py ##:##:##:##:##:##

The MAC argument is required. ##:##:##:##:##:## is a placeholder, not a device.
"""
from __future__ import annotations

import asyncio
import sys

from cbpi4_BrewVision.logic import decode_temp_c, validate_mac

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


async def main(mac):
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
    print("Usage: python3 test_brewvision.py ##:##:##:##:##:##", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        _die("A real BrewVision MAC address is required.")
    try:
        mac = validate_mac(sys.argv[1])
    except ValueError as exc:
        _die("Error: %s" % exc)
    try:
        asyncio.run(main(mac))
    except KeyboardInterrupt:
        print("\nStopped.")
