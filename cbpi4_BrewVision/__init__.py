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
"""CraftBeerPi4 BrewVision package.

The sensor plugin lives in ``cbpi4_BrewVision.plugin``. Importing this package
does not load CraftBeerPi, so the collector and scanner CLIs work outside CBPi.
"""


def setup(cbpi):
    """CraftBeerPi entry point. Loads the plugin module on first use."""
    from .plugin import setup as _setup

    return _setup(cbpi)
