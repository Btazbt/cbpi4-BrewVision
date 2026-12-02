# -*- coding: utf-8 -*-
"""
CraftBeerPi listener for BrewVision.

This plugin does not open Bluetooth. brewvision_collector.py owns the
thermometer and pushes one JSON object per line:

    {"mac":"##:##:##:##:##:##","temp_c":25.4,"battery":86}

``##:##:##:##:##:##`` is a placeholder. The sensor requires the thermometer's
real MAC address. Default listen address is 127.0.0.1:5599.

Sensor classes live in ``sensor.py`` so importing ``cbpi4_BrewVision.logic``
does not require CraftBeerPi to be installed.
"""
from __future__ import annotations


def setup(cbpi):
    """Register BrewVision sensors. Called by CraftBeerPi's plugin entry point."""
    from .sensor import setup as register_sensors

    register_sensors(cbpi)
