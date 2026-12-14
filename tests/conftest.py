"""Stand-ins so unit tests do not need CraftBeerPi or Bluetooth."""

import sys
import types
from enum import Enum


def _install_cbpi_stub():
    cbpi = types.ModuleType("cbpi")
    cbpi.__path__ = []
    api = types.ModuleType("cbpi.api")
    api.__path__ = []
    base = types.ModuleType("cbpi.api.base")
    dataclasses = types.ModuleType("cbpi.api.dataclasses")

    class CBPiBase:
        pass

    class CBPiSensor:
        def __init__(self, cbpi, id, props):
            self.cbpi = cbpi
            self.id = id
            self.props = props
            self.updates = []
            self.running = False

        async def push_update(self, value, mqtt=True):
            self.updates.append(value)

    class _Property:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class Property:
        Text = _Property
        Number = _Property
        Select = _Property

    def parameters(props):
        def deco(cls):
            cls.cbpi_parameters = props
            return cls

        return deco

    class NotificationType(Enum):
        INFO = "info"
        WARNING = "warning"
        ERROR = "error"
        SUCCESS = "success"

    api.CBPiSensor = CBPiSensor
    api.Property = Property
    api.parameters = parameters
    api.__all__ = ["CBPiSensor", "Property", "parameters"]
    base.CBPiBase = CBPiBase
    dataclasses.NotificationType = NotificationType
    cbpi.api = api

    sys.modules["cbpi"] = cbpi
    sys.modules["cbpi.api"] = api
    sys.modules["cbpi.api.base"] = base
    sys.modules["cbpi.api.dataclasses"] = dataclasses


def _ensure_module(name, package):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    if package and not hasattr(module, "__path__"):
        module.__path__ = []
    return module


def _install_bluetooth_stubs_if_needed():
    """test_brewvision.py imports the scanner, which imports bleak at load."""
    try:
        from bleak import BleakClient  # noqa: F401
    except ImportError:
        bleak = _ensure_module("bleak", True)
        bleak.BleakClient = type("BleakClient", (), {})
        bleak.BleakScanner = type("BleakScanner", (), {})


_install_cbpi_stub()
_install_bluetooth_stubs_if_needed()
