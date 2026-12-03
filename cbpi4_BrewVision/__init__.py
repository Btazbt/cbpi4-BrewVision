# -*- coding: utf-8 -*-
"""CraftBeerPi4 BrewVision package.

The sensor plugin lives in ``cbpi4_BrewVision.plugin``. Importing this package
does not load CraftBeerPi, so the collector and scanner CLIs work outside CBPi.
"""


def setup(cbpi):
    """CraftBeerPi entry point. Loads the plugin module on first use."""
    from .plugin import setup as _setup

    return _setup(cbpi)
