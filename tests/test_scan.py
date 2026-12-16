"""Scanner helpers that do not open Bluetooth."""

import pytest

from cbpi4_BrewVision import scan


def test_c_to_f():
    assert scan.c_to_f(0) == 32
    assert scan.c_to_f(100) == 212


def test_notification_handler_ignores_short_packets(capsys):
    scan.notification_handler(None, bytearray([25]))
    assert "Ignored reading" in capsys.readouterr().out


def test_notification_handler_prints_celsius_and_fahrenheit(capsys):
    scan.notification_handler(None, bytearray([25, 4]))
    out = capsys.readouterr().out
    assert "25.4" in out
    assert "77.7" in out


@pytest.mark.skip(
    reason="Requires a powered-on BrewVision thermometer and BlueZ. "
    "On the Pi, run brewvision-scan or python3 tests/test_brewvision.py."
)
def test_live_brewvision_scan():
    """tests/test_brewvision.py is the hardware CLI and is excluded from pytest."""
