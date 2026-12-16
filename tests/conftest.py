"""Install stand-ins so unit tests do not need CraftBeerPi or Bluetooth."""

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

    class CBPiExtension:
        def __init__(self, cbpi=None, *args, **kwargs):
            self.cbpi = cbpi

    def on_startup(name, order=0):
        def deco(func):
            func.on_startup = True
            func.name = name
            func.order = order
            return func

        return deco

    class ConfigType(Enum):
        STRING = "string"
        NUMBER = "number"
        SELECT = "select"

    api.CBPiSensor = CBPiSensor
    api.CBPiExtension = CBPiExtension
    api.Property = Property
    api.parameters = parameters
    api.on_startup = on_startup
    api.__all__ = [
        "CBPiSensor",
        "CBPiExtension",
        "Property",
        "parameters",
        "on_startup",
    ]
    base.CBPiBase = CBPiBase
    dataclasses.NotificationType = NotificationType
    cbpi.api = api
    config_mod = types.ModuleType("cbpi.api.config")
    config_mod.ConfigType = ConfigType

    sys.modules["cbpi"] = cbpi
    sys.modules["cbpi.api"] = api
    sys.modules["cbpi.api.base"] = base
    sys.modules["cbpi.api.config"] = config_mod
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
    try:
        import bleak  # noqa: F401
        from bleak.backends.device import BLEDevice  # noqa: F401
        from bleak.backends.scanner import AdvertisementData  # noqa: F401
        from dbus_next import BusType, Variant  # noqa: F401
        from dbus_next.aio import MessageBus  # noqa: F401
        from dbus_next.service import ServiceInterface, method  # noqa: F401
    except ImportError:
        pass
    else:
        return

    bleak = _ensure_module("bleak", True)
    _ensure_module("bleak.backends", True)
    device = _ensure_module("bleak.backends.device", False)
    scanner = _ensure_module("bleak.backends.scanner", False)
    bleak.BleakClient = getattr(bleak, "BleakClient", type("BleakClient", (), {}))
    bleak.BleakScanner = getattr(bleak, "BleakScanner", type("BleakScanner", (), {}))
    device.BLEDevice = getattr(device, "BLEDevice", type("BLEDevice", (), {}))
    scanner.AdvertisementData = getattr(
        scanner, "AdvertisementData", type("AdvertisementData", (), {})
    )

    dbus = _ensure_module("dbus_next", True)
    aio = _ensure_module("dbus_next.aio", False)
    service = _ensure_module("dbus_next.service", False)

    if not hasattr(dbus, "BusType"):
        dbus.BusType = type("BusType", (), {"SYSTEM": "system"})

    if not hasattr(dbus, "Variant"):

        class Variant:
            def __init__(self, signature, value):
                self.signature = signature
                self.value = value

        dbus.Variant = Variant

    if not hasattr(aio, "MessageBus"):
        aio.MessageBus = type("MessageBus", (), {})

    if not hasattr(service, "ServiceInterface"):

        class ServiceInterface:
            def __init__(self, name):
                self.name = name

        service.ServiceInterface = ServiceInterface

    if not hasattr(service, "method"):

        def method(*args, **kwargs):
            def deco(fn):
                return fn

            return deco

        service.method = method


_install_cbpi_stub()
_install_bluetooth_stubs_if_needed()
