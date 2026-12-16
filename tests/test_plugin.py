"""Unit tests for the CraftBeerPi listener. CraftBeerPi itself is stubbed."""

import asyncio
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from cbpi4_BrewVision import plugin, service
from cbpi4_BrewVision import setup as package_setup


@pytest.fixture(autouse=True)
def _clear_hubs():
    plugin._SERVERS.clear()
    yield

    async def close():
        for hub in list(plugin._SERVERS.values()):
            server = hub.server
            if server is not None:
                server.close()
                await server.wait_closed()
        plugin._SERVERS.clear()

    asyncio.run(close())


def _temp_sensor(**props):
    values = {
        "MAC Address": "",
        "Listen Host": "127.0.0.1",
        "Listen Port": 5599,
        "Unit": "C",
        "Offset": 0,
        "Interval": 0,
    }
    values.update(props)
    return plugin.BrewVisionSensor(None, "temp", values)


def _battery_sensor(**props):
    values = {
        "MAC Address": "",
        "Listen Host": "127.0.0.1",
        "Listen Port": 5599,
        "Interval": 30,
    }
    values.update(props)
    return plugin.BrewVisionBattery(None, "batt", values)


def test_package_import_does_not_load_craftbeerpi():
    script = (
        "import sys\n"
        "for name in list(sys.modules):\n"
        "    if name == 'cbpi' or name.startswith('cbpi.') or name.startswith('cbpi4_BrewVision'):\n"
        "        del sys.modules[name]\n"
        "import cbpi4_BrewVision\n"
        "assert 'cbpi' not in sys.modules\n"
        "assert 'cbpi4_BrewVision.plugin' not in sys.modules\n"
    )
    subprocess.check_call([sys.executable, "-c", script])


def test_setup_registers_both_sensors():
    registered = {}

    class FakeCbpi:
        class plugin:
            @staticmethod
            def register(name, cls):
                registered[name] = cls

    package_setup(FakeCbpi())
    assert registered["BrewVision"].__name__ == "BrewVisionSensor"
    assert registered["BrewVision Battery"].__name__ == "BrewVisionBattery"
    assert registered["BrewVision Service"] is plugin.BrewVisionService
    assert plugin.BrewVisionService.ensure_collector_service.on_startup is True


def test_temperature_conversion_and_mac_normalization():
    sensor = _temp_sensor(
        **{"MAC Address": "aa-bb-cc-dd-ee-ff", "Unit": "F", "Offset": 1.5}
    )
    assert sensor.mac == "AA:BB:CC:DD:EE:FF"
    assert sensor.get_unit() == "°F"
    assert sensor._convert(0) == 33.5
    assert sensor._convert(100) == 213.5

    celsius = _temp_sensor(**{"Unit": "C", "Offset": 0.26})
    assert celsius.get_unit() == "°C"
    assert celsius._convert(20) == 20.26
    assert celsius.get_state() == {"value": 0.0}


def test_defaults_when_properties_are_blank():
    sensor = _temp_sensor(
        **{
            "MAC Address": None,
            "Listen Host": "",
            "Listen Port": None,
            "Unit": "",
            "Offset": None,
            "Interval": None,
        }
    )
    assert sensor.mac == ""
    assert sensor._config_error
    assert "placeholder" in sensor._config_error.lower() or "required" in sensor._config_error.lower()
    assert sensor.host == "127.0.0.1"
    assert sensor.port == 5599
    assert sensor.unit == "F"
    assert sensor.offset == 0
    assert sensor.interval == 2


def test_message_filtering_and_interval():
    async def scenario():
        sensor = _temp_sensor(
            **{
                "MAC Address": "AA:BB:CC:DD:EE:FF",
                "Unit": "C",
                "Offset": 0,
                "Interval": 1000,
            }
        )
        now = asyncio.get_event_loop().time()
        sensor._last_push = now - 1001
        await sensor._on_msg({"mac": "aa:bb:cc:dd:ee:ff", "temp_c": 21.5})
        assert sensor.updates == [21.5]

        await sensor._on_msg({"mac": "11:22:33:44:55:66", "temp_c": 99})
        await sensor._on_msg({"temp_c": 22})
        await sensor._on_msg({"mac": "AA:BB:CC:DD:EE:FF"})
        assert sensor.updates == [21.5]

        sensor._last_push = asyncio.get_event_loop().time() - 1001
        await sensor._on_msg({"mac": "", "temp_c": 10})
        assert sensor.updates == [21.5]

    asyncio.run(scenario())


def test_blank_or_placeholder_mac_is_rejected():
    async def scenario():
        sensor = _temp_sensor(**{"MAC Address": "", "Unit": "F", "Interval": 0})
        await sensor._on_msg({"mac": "11:22:33:44:55:66", "temp_c": 0})
        assert sensor.updates == []
        assert sensor._config_error
        placeholder = _temp_sensor(
            **{"MAC Address": "##:##:##:##:##:##", "Unit": "C", "Interval": 0}
        )
        await placeholder._on_msg({"mac": "11:22:33:44:55:66", "temp_c": 1})
        assert placeholder.updates == []
        assert "placeholder" in placeholder._config_error.lower()

    asyncio.run(scenario())


def test_battery_updates_respect_mac_and_interval():
    async def scenario():
        sensor = _battery_sensor(**{"MAC Address": "AA:BB:CC:DD:EE:FF", "Interval": 30})
        await sensor._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "battery": 86})
        assert sensor.updates == [86]
        assert sensor.get_state() == {"value": 86}
        assert sensor.get_unit() == "%"

        await sensor._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "battery": 86})
        await sensor._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "battery": 70})
        await sensor._on_msg({"mac": "11:22:33:44:55:66", "battery": 10})
        await sensor._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "temp_c": 20})
        assert sensor.updates == [86]

        sensor._battery.last_push = asyncio.get_event_loop().time() - 31
        await sensor._on_msg({"mac": "aa:bb:cc:dd:ee:ff", "battery": "70"})
        assert sensor.updates == [86, 70]

    asyncio.run(scenario())


def test_sensors_share_one_hub_per_address():
    first = plugin._hub("127.0.0.1", 5599)
    second = plugin._hub("127.0.0.1", 5599)
    other = plugin._hub("127.0.0.1", 5600)
    assert first is second
    assert other is not first


def test_hub_parses_json_lines_and_isolates_subscriber_errors():
    async def scenario():
        hub = plugin._Hub("127.0.0.1", 0)
        seen = []

        async def broken(_msg):
            raise RuntimeError("subscriber failed")

        async def record(msg):
            seen.append(msg)

        hub.subscribe(broken)
        hub.subscribe(record)
        try:
            await hub.ensure()
            port = hub.server.sockets[0].getsockname()[1]
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            payload = (
                b'{"mac":"AA:BB:CC:DD:EE:FF","temp_c":21.5,"battery":80}\n'
                b"not-json\n"
                b'{"temp_c":1}\n'
            )
            writer.write(payload)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            for _ in range(100):
                if len(seen) >= 2:
                    break
                await asyncio.sleep(0.01)
            hub.unsubscribe(record)
            assert [msg.get("temp_c") for msg in seen] == [21.5, 1]
            assert record not in hub.subs
        finally:
            if hub.server is not None:
                hub.server.close()
                await hub.server.wait_closed()

    asyncio.run(scenario())


def test_sensor_start_and_stop_round_trip_a_reading():
    async def scenario():
        sensor = _temp_sensor(
            **{
                "MAC Address": "AA:BB:CC:DD:EE:FF",
                "Listen Port": 0,
                "Unit": "C",
                "Interval": 0,
            }
        )
        await sensor.start()
        assert sensor.running is True
        assert sensor._on_msg in sensor._hub.subs
        port = sensor._hub.server.sockets[0].getsockname()[1]
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b'{"mac":"AA:BB:CC:DD:EE:FF","temp_c": 12.5, "battery": 50}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        for _ in range(100):
            if sensor.updates:
                break
            await asyncio.sleep(0.01)
        assert sensor.value == 12.5
        assert sensor.updates == [12.5]
        await sensor.stop()
        assert sensor.running is False
        assert sensor._on_msg not in sensor._hub.subs

    asyncio.run(scenario())


class _Setting:
    def __init__(self, value):
        self.value = value


class _Config:
    def __init__(self):
        self.cache = {}
        self.added = []

    async def add(self, name, value, type, description, source="craftbeerpi", options=None):
        self.added.append(
            {
                "name": name,
                "value": value,
                "type": type,
                "source": source,
                "options": options,
            }
        )
        self.cache[name] = _Setting(value)


def _service_cbpi(config=None, sensors=None, register=True):
    cbpi = SimpleNamespace(
        config=config if config is not None else _Config(),
        sensor=SimpleNamespace(data=list(sensors or [])),
    )
    if register:
        cbpi.register = lambda *args, **kwargs: None
    return cbpi


def _thermometer(mac="AA:BB:CC:DD:EE:FF", host="10.0.0.5", port=5602, kind="BrewVision"):
    return SimpleNamespace(
        type=kind,
        props={
            "MAC Address": mac,
            "Listen Host": host,
            "Listen Port": port,
        },
    )


def test_service_settings_default_to_on_and_are_not_overwritten():
    async def scenario():
        config = _Config()
        ext = plugin.BrewVisionService(_service_cbpi(config))
        assert await ext._resolve_target() is None
        names = [item["name"] for item in config.added]
        assert names == [plugin.MAC_SETTING, plugin.AUTO_SETTING]
        auto = next(item for item in config.added if item["name"] == plugin.AUTO_SETTING)
        assert auto["value"] == "Yes"
        assert auto["source"] == "cbpi4-BrewVision"
        assert config.cache[plugin.MAC_SETTING].value == ""

        config.cache[plugin.MAC_SETTING] = _Setting("AA:BB:CC:DD:EE:FF")
        config.cache[plugin.AUTO_SETTING] = _Setting("No")
        added = len(config.added)
        assert await ext._resolve_target() is None
        assert len(config.added) == added
        assert config.cache[plugin.AUTO_SETTING].value == "No"
        assert config.cache[plugin.MAC_SETTING].value == "AA:BB:CC:DD:EE:FF"

    asyncio.run(scenario())


def test_service_uses_sensor_mac_when_the_setting_is_empty():
    async def scenario():
        config = _Config()
        config.cache[plugin.MAC_SETTING] = _Setting("")
        config.cache[plugin.AUTO_SETTING] = _Setting("Yes")
        sensors = [
            _thermometer("11:22:33:44:55:66", "127.0.0.1", 1, "BrewVision Battery"),
            _thermometer("aa-bb-cc-dd-ee-ff", "10.0.0.5", "5602", "BrewVision"),
        ]
        ext = plugin.BrewVisionService(_service_cbpi(config, sensors))
        assert await ext._resolve_target() == ("AA:BB:CC:DD:EE:FF", "10.0.0.5", 5602)

        config.cache[plugin.MAC_SETTING] = _Setting("BB:BB:BB:BB:BB:BB")
        assert await ext._resolve_target() == ("BB:BB:BB:BB:BB:BB", "10.0.0.5", 5602)

    asyncio.run(scenario())


def test_service_install_does_not_block_startup(monkeypatch):
    release = threading.Event()
    called = threading.Event()

    def slow(mac, host, port, noninteractive=False, **kwargs):
        called.set()
        assert noninteractive is True
        assert mac == "AA:BB:CC:DD:EE:FF"
        release.wait(3)
        return service.ServiceResult(True, "installed", "ok")

    monkeypatch.setattr(plugin, "install_service", slow)

    async def scenario():
        config = _Config()
        config.cache[plugin.MAC_SETTING] = _Setting("AA:BB:CC:DD:EE:FF")
        config.cache[plugin.AUTO_SETTING] = _Setting("Yes")
        ext = plugin.BrewVisionService(_service_cbpi(config))
        started = time.monotonic()
        await ext.ensure_collector_service()
        assert time.monotonic() - started < 0.5
        try:
            for _ in range(100):
                if called.is_set():
                    break
                await asyncio.sleep(0.02)
            assert called.is_set()
        finally:
            release.set()
        await ext._task

    asyncio.run(scenario())


def test_service_install_failure_does_not_raise(monkeypatch):
    monkeypatch.setattr(
        plugin,
        "install_service",
        lambda *args, **kwargs: service.ServiceResult(
            False,
            "failed",
            "Run: brewvision-collector install-service --mac AA:BB:CC:DD:EE:FF",
        ),
    )

    async def scenario():
        config = _Config()
        config.cache[plugin.MAC_SETTING] = _Setting("AA:BB:CC:DD:EE:FF")
        config.cache[plugin.AUTO_SETTING] = _Setting("Yes")
        ext = plugin.BrewVisionService(_service_cbpi(config))
        await ext._run()

    asyncio.run(scenario())


def test_startup_uses_the_unresolved_venv_collector(tmp_path, monkeypatch):
    """CraftBeerPi startup installs the venv script when python is a symlink.

    A later startup sees that unit as current and does not rewrite it.
    """
    from tests.test_service import _isolate_lookup, _root_systemctl, _symlinked_venv

    venv, interpreter, script, decoy = _symlinked_venv(tmp_path)
    unit = tmp_path / "brewvision-collector.service"
    monkeypatch.setattr(service, "UNIT_PATH", str(unit))
    monkeypatch.setattr(service, "systemd_present", lambda: True)
    _isolate_lookup(monkeypatch, interpreter, venv, scripts=None, which=None)
    calls = []
    _root_systemctl(monkeypatch, calls)

    config = _Config()
    config.cache[plugin.MAC_SETTING] = _Setting("AA:BB:CC:DD:EE:FF")
    config.cache[plugin.AUTO_SETTING] = _Setting("Yes")

    async def start():
        ext = plugin.BrewVisionService(_service_cbpi(config))
        await ext.ensure_collector_service()
        await ext._task

    asyncio.run(start())
    text = unit.read_text(encoding="utf-8")
    assert text == service.render_unit(str(script), "AA:BB:CC:DD:EE:FF", "127.0.0.1", 5599, "bt")
    assert os.path.abspath(decoy) not in text
    assert any("daemon-reload" in cmd for cmd in calls)

    calls.clear()
    asyncio.run(start())
    assert unit.read_text(encoding="utf-8") == text
    assert calls == [
        ["systemctl", "is-enabled", service.UNIT_NAME],
        ["systemctl", "is-active", service.UNIT_NAME],
    ]


def test_service_without_an_event_loop_runs_on_a_thread(monkeypatch):
    called = []

    def record(*args, **kwargs):
        called.append((args, kwargs))
        return service.ServiceResult(True, "installed", "ok")

    monkeypatch.setattr(plugin, "install_service", record)
    cbpi = SimpleNamespace(sensor=SimpleNamespace(data=[_thermometer()]))
    ext = plugin.BrewVisionService(cbpi)
    assert isinstance(ext._task, threading.Thread)
    ext._task.join(2)
    assert called
    assert called[0][0][0] == "AA:BB:CC:DD:EE:FF"
    assert called[0][1]["noninteractive"] is True
