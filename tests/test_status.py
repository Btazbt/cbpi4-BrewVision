"""Status logic: collector process command line, and listener data age."""

import asyncio
import os
from pathlib import Path

import pytest

from cbpi4_BrewVision import setup as package_setup
from cbpi4_BrewVision import plugin
from cbpi4_BrewVision.status import (
    DATA_NO_DATA,
    DATA_RECEIVED,
    PROCESS_NOT_RUNNING,
    PROCESS_RUNNING,
    cmdline_is_collector,
    collector_process_running,
    data_label,
    positive_seconds,
    process_label,
)
from cbpi.api.dataclasses import NotificationType


def _labels(cls):
    labels = []
    for prop in cls.cbpi_parameters:
        label = prop.kwargs.get("label")
        if label is None and prop.args:
            label = prop.args[0]
        labels.append(label)
    return labels


def _write_cmdline(proc_root, pid, cmdline):
    folder = Path(proc_root) / str(pid)
    folder.mkdir()
    (folder / "cmdline").write_bytes(cmdline)


@pytest.mark.parametrize(
    "cmdline, expected",
    [
        (
            b"/usr/bin/python3\x00/home/pi/.local/bin/brewvision-collector\x00AA:BB:CC:DD:EE:FF\x00",
            True,
        ),
        (
            b"sudo\x00/usr/local/bin/brewvision-collector\x00AA:BB:CC:DD:EE:FF\x00",
            True,
        ),
        (
            b"/opt/other-venv/bin/python3.11\x00/opt/other-venv/bin/brewvision-collector\x00",
            True,
        ),
        (
            "python3 /home/pi/cbpi4-BrewVision/brewvision_collector.py 127.0.0.1 5599",
            True,
        ),
        (
            b"/opt/venv/bin/python3.11\x00/opt/venv/lib/brewvision_collector.py\x00",
            True,
        ),
        (
            b"python3\x00-m\x00cbpi4_BrewVision.collector\x00",
            True,
        ),
        (
            b"/usr/bin/python3\x00/usr/local/bin/cbpi\x00start\x00",
            False,
        ),
        (
            b"python3\x00/usr/local/bin/brewvision-scan\x00",
            False,
        ),
        (
            b"python3\x00-m\x00cbpi4_BrewVision.scan\x00",
            False,
        ),
        (
            b"python3\x00-m\x00cbpi4_BrewVision.plugin\x00",
            False,
        ),
        (
            b"sudo\x00-u\x00root\x00/opt/other-venv/bin/brewvision-collector\x00",
            True,
        ),
        (
            b"/opt/venv/bin/python\x00/opt/venv/bin/brewvision-collector\x00--mac\x00AA:BB:CC:DD:EE:FF\x00--host\x00127.0.0.1\x00--port\x005599\x00",
            True,
        ),
        (
            b"/opt/venv/bin/brewvision-collector\x00--mac\x00AA:BB:CC:DD:EE:FF\x00",
            True,
        ),
        (
            b"vim\x00/home/pi/brewvision_collector.py\x00",
            False,
        ),
        (
            b"nano\x00brewvision-collector\x00",
            False,
        ),
    ],
)
def test_cmdline_match_ignores_owner_and_interpreter_path(cmdline, expected):
    assert cmdline_is_collector(cmdline) is expected


def test_process_scan_reads_cmdline_only(tmp_path):
    _write_cmdline(
        tmp_path,
        40,
        b"/usr/bin/python3\x00/usr/local/bin/cbpi\x00start\x00",
    )
    # A root-owned collector is still just a cmdline. No uid file is consulted.
    _write_cmdline(
        tmp_path,
        41,
        b"sudo\x00/opt/other-venv/bin/brewvision-collector\x00AA:BB:CC:DD:EE:FF\x00",
    )
    (tmp_path / "41" / "status").write_text("Uid:\t0\t0\t0\t0\n")
    (tmp_path / "not-a-pid").mkdir()
    (tmp_path / "not-a-pid" / "cmdline").write_bytes(b"brewvision-collector\x00")
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "cmdline").write_bytes(b"")
    assert collector_process_running(str(tmp_path)) is True
    assert process_label(True) == PROCESS_RUNNING
    assert process_label(False) == PROCESS_NOT_RUNNING


def test_process_scan_missing_or_empty_proc(tmp_path):
    assert collector_process_running(str(tmp_path / "missing")) is False
    assert collector_process_running(str(tmp_path)) is False


def test_this_pytest_process_is_not_the_collector():
    if not os.path.isdir("/proc"):
        pytest.skip("no /proc")
    own = Path("/proc") / str(os.getpid()) / "cmdline"
    assert cmdline_is_collector(own.read_bytes()) is False


@pytest.mark.parametrize(
    "last, now, timeout, expected",
    [
        (None, 100, 60, DATA_NO_DATA),
        (90, 100, 60, DATA_RECEIVED),
        (40, 100, 60, DATA_RECEIVED),
        (39, 100, 60, DATA_NO_DATA),
        (0, 60, 60, DATA_RECEIVED),
        (0, 61, 60, DATA_NO_DATA),
        (100, None, 60, DATA_NO_DATA),
        (50, 100, "", DATA_RECEIVED),
        (50, 100, "nope", DATA_RECEIVED),
        (10, 100, "30", DATA_NO_DATA),
    ],
)
def test_data_label_uses_timeout(last, now, timeout, expected):
    assert data_label(last, now, timeout) == expected


def test_positive_seconds():
    assert positive_seconds(None, 60) == 60
    assert positive_seconds("", 5) == 5
    assert positive_seconds("45", 60) == 45
    assert positive_seconds(0, 60) == 1
    assert positive_seconds(-4, 60) == 1
    assert positive_seconds("bogus", 30) == 30


def test_existing_sensor_properties_unchanged():
    assert _labels(plugin.BrewVisionSensor) == [
        "MAC Address",
        "Listen Host",
        "Listen Port",
        "Unit",
        "Offset",
        "Interval",
        "Stale Timeout",
    ]
    assert _labels(plugin.BrewVisionBattery) == [
        "MAC Address",
        "Listen Host",
        "Listen Port",
        "Interval",
    ]
    assert _labels(plugin.BrewVisionCollectorStatus) == ["Interval"]
    assert _labels(plugin.BrewVisionDataStatus) == [
        "Listen Host",
        "Listen Port",
        "Timeout",
        "Interval",
    ]


def test_setup_registers_status_sensors():
    registered = {}

    class FakeCbpi:
        class plugin:
            @staticmethod
            def register(name, cls):
                registered[name] = cls

    package_setup(FakeCbpi())
    assert registered["BrewVision"].__name__ == "BrewVisionSensor"
    assert registered["BrewVision Battery"].__name__ == "BrewVisionBattery"
    assert registered["BrewVision Collector Status"].__name__ == "BrewVisionCollectorStatus"
    assert registered["BrewVision Data Status"].__name__ == "BrewVisionDataStatus"


def test_temperature_and_battery_still_accept_a_reading():
    async def go():
        temp = plugin.BrewVisionSensor(
            None,
            "t",
            {
                "MAC Address": "aa-bb-cc-dd-ee-ff",
                "Unit": "C",
                "Offset": 0,
                "Interval": 0,
            },
        )
        assert temp.mac == "AA:BB:CC:DD:EE:FF"
        assert temp.get_unit() == "°C"
        await temp._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "temp_c": 10, "battery": 80})
        assert temp.value == 10
        assert temp.updates == [10]
        await temp._on_msg({"mac": "11:22:33:44:55:66", "temp_c": 99})
        assert temp.value == 10

        battery = plugin.BrewVisionBattery(
            None,
            "b",
            {"MAC Address": "AA:BB:CC:DD:EE:FF", "Interval": 30},
        )
        assert battery.get_unit() == "%"
        await battery._on_msg(
            {"mac": "AA:BB:CC:DD:EE:FF", "battery": 80, "temp_c": 10}
        )
        assert battery.value == 80
        assert battery.updates == [80]

        # Stock CBPi push_update is synchronous. Awaiting it used to raise,
        # and the listener swallowed that, so the Value column stayed blank.
        sent = []

        def push_sync(value, mqtt=True):
            sent.append(value)

        temp.push_update = push_sync
        temp._last_push = 0
        await temp._on_msg({"mac": "AA:BB:CC:DD:EE:FF", "temp_c": 12})
        assert sent == [12]

    asyncio.run(go())


def test_plugin_source_has_no_bluetooth_or_psutil():
    import inspect

    for module in (plugin, __import__("cbpi4_BrewVision.status", fromlist=["status"])):
        source = inspect.getsource(module)
        assert "bleak" not in source
        assert "dbus" not in source
        assert "psutil" not in source


class _Notes:
    def __init__(self):
        self.notes = []

    def notify(self, title, message, kind, action=None):
        self.notes.append((title, message, kind))


def _stop_after(sensor, count):
    calls = {"n": 0}

    async def sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= count:
            sensor.running = False

    return sleep


def test_process_sensor_reports_running_without_notifying_on_first_sample(monkeypatch):
    monkeypatch.setattr(plugin, "collector_process_running", lambda: True)
    cbpi = _Notes()
    sensor = plugin.BrewVisionCollectorStatus(cbpi, "proc", {"Interval": 5})
    sensor.running = True
    monkeypatch.setattr(plugin.asyncio, "sleep", _stop_after(sensor, 1))
    asyncio.run(sensor.run())
    assert sensor.value == PROCESS_RUNNING
    assert sensor.get_state() == {"value": PROCESS_RUNNING}
    assert sensor.get_unit() == ""
    assert sensor.updates == [PROCESS_RUNNING]
    assert cbpi.notes == []


def test_process_sensor_notifies_when_collector_stops(monkeypatch):
    state = {"running": True}

    def checker():
        return state["running"]

    monkeypatch.setattr(plugin, "collector_process_running", checker)
    cbpi = _Notes()
    sensor = plugin.BrewVisionCollectorStatus(cbpi, "proc", {})
    sensor.running = True

    async def sleep(_seconds):
        if state["running"]:
            state["running"] = False
            return
        sensor.running = False

    monkeypatch.setattr(plugin.asyncio, "sleep", sleep)
    asyncio.run(sensor.run())
    assert sensor.updates == [PROCESS_RUNNING, PROCESS_NOT_RUNNING]
    assert cbpi.notes == [
        ("BrewVision collector", "Collector is not running", NotificationType.WARNING)
    ]


def test_process_sensor_notifies_when_collector_starts(monkeypatch):
    state = {"running": False}

    monkeypatch.setattr(plugin, "collector_process_running", lambda: state["running"])
    cbpi = _Notes()
    sensor = plugin.BrewVisionCollectorStatus(cbpi, "proc", {"Interval": "2"})
    assert sensor.interval == 2
    sensor.running = True

    async def sleep(_seconds):
        if not state["running"]:
            state["running"] = True
            return
        sensor.running = False

    monkeypatch.setattr(plugin.asyncio, "sleep", sleep)
    asyncio.run(sensor.run())
    assert sensor.updates == [PROCESS_NOT_RUNNING, PROCESS_RUNNING]
    assert cbpi.notes == [
        ("BrewVision collector", "Collector is running", NotificationType.SUCCESS)
    ]


def test_data_sensor_timeout_and_transition(monkeypatch):
    clock = {"t": 1_000.0}

    monkeypatch.setattr(plugin.time, "monotonic", lambda: clock["t"])
    cbpi = _Notes()
    sensor = plugin.BrewVisionDataStatus(
        cbpi,
        "data",
        {
            "Listen Host": "",
            "Listen Port": None,
            "Timeout": 30,
            "Interval": 0,
        },
    )
    assert sensor.host == "127.0.0.1"
    assert sensor.port == 5599
    assert sensor.timeout == 30
    assert sensor.interval == 1
    sensor._hub = plugin._Hub("127.0.0.1", 5599)
    sensor._hub.last_line_at = 990.0
    sensor.running = True

    async def sleep(_seconds):
        if clock["t"] == 1_000.0:
            clock["t"] = 1_030.0
            return
        sensor.running = False

    monkeypatch.setattr(plugin.asyncio, "sleep", sleep)
    asyncio.run(sensor.run())
    # age 10s -> 1; age 40s with a 30s timeout -> 0
    assert sensor.updates == [DATA_RECEIVED, DATA_NO_DATA]
    assert cbpi.notes == [
        ("BrewVision data", "No data received", NotificationType.WARNING)
    ]


def test_data_sensor_with_no_line_stays_no_data(monkeypatch):
    monkeypatch.setattr(plugin.time, "monotonic", lambda: 50.0)
    cbpi = _Notes()
    sensor = plugin.BrewVisionDataStatus(cbpi, "data", {"Timeout": 60, "Interval": 5})
    sensor._hub = plugin._Hub("127.0.0.1", 5599)
    sensor.running = True
    monkeypatch.setattr(plugin.asyncio, "sleep", _stop_after(sensor, 2))
    asyncio.run(sensor.run())
    assert sensor.updates == [DATA_NO_DATA, DATA_NO_DATA]
    assert cbpi.notes == []


def _assert_numeric_status(value):
    """cbpi4gui formats this as a number. A string blanks Hardware -> Sensors.

    ``bool`` is a subclass of ``int``, so check the exact type. ``True`` is
    not a sensor reading.
    """
    assert type(value) in (int, float)
    assert value in (0, 1)


def test_status_sensor_values_are_numbers(monkeypatch):
    collector = plugin.BrewVisionCollectorStatus(None, "proc", {"Interval": 5})
    data = plugin.BrewVisionDataStatus(None, "data", {"Timeout": 30, "Interval": 5})
    # Default before the first check is the number 0.
    assert collector.get_state() == {"value": 0}
    assert data.get_state() == {"value": 0}
    _assert_numeric_status(collector.get_state()["value"])
    _assert_numeric_status(data.get_state()["value"])

    state = {"running": False}
    monkeypatch.setattr(plugin, "collector_process_running", lambda: state["running"])
    notes = _Notes()
    collector.cbpi = notes
    collector.running = True

    async def collector_sleep(_seconds):
        if not state["running"]:
            state["running"] = True
            return
        collector.running = False

    monkeypatch.setattr(plugin.asyncio, "sleep", collector_sleep)
    asyncio.run(collector.run())
    assert collector.updates == [0, 1]
    for value in collector.updates:
        _assert_numeric_status(value)
    assert collector.get_state() == {"value": 1}
    assert notes.notes == [
        ("BrewVision collector", "Collector is running", NotificationType.SUCCESS)
    ]
    assert all(isinstance(message, str) for _title, message, _kind in notes.notes)

    clock = {"t": 1000.0}
    monkeypatch.setattr(plugin.time, "monotonic", lambda: clock["t"])
    data_notes = _Notes()
    data.cbpi = data_notes
    data._hub = plugin._Hub("127.0.0.1", 5599)
    data._hub.last_line_at = 990.0
    data.running = True

    async def data_sleep(_seconds):
        if clock["t"] == 1000.0:
            clock["t"] = 1030.0
            return
        data.running = False

    monkeypatch.setattr(plugin.asyncio, "sleep", data_sleep)
    asyncio.run(data.run())
    assert data.updates == [1, 0]
    for value in data.updates:
        _assert_numeric_status(value)
    assert data.get_state() == {"value": 0}
    assert data_notes.notes == [
        ("BrewVision data", "No data received", NotificationType.WARNING)
    ]
    assert all(isinstance(message, str) for _title, message, _kind in data_notes.notes)


def test_listener_records_lines_and_still_delivers_json():
    async def go():
        plugin._SERVERS.clear()
        hub = plugin._hub("127.0.0.1", 0)
        seen = []

        async def on_msg(msg):
            seen.append(msg)

        hub.subscribe(on_msg)
        await hub.ensure()
        try:
            port = hub.server.sockets[0].getsockname()[1]
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)

            async def wait_for(pred):
                for _ in range(100):
                    if pred():
                        return
                    await asyncio.sleep(0.02)
                raise AssertionError("timed out waiting for the listener")

            assert hub.last_line_at is None
            writer.write(b"\n")
            await writer.drain()
            await wait_for(lambda: hub.lines_seen >= 1)
            assert hub.last_line_at is None
            assert seen == []

            writer.write(b"not-json\n")
            await writer.drain()
            await wait_for(lambda: hub.lines_seen >= 2 and hub.last_line_at is not None)
            noted = hub.last_line_at
            assert seen == []
            assert data_label(noted, noted, 60) == DATA_RECEIVED

            await asyncio.sleep(0.02)
            writer.write(b'{"mac":"AA","temp_c":21.5,"battery":70}\n')
            await writer.drain()
            await wait_for(lambda: seen != [])
            assert seen == [{"mac": "AA", "temp_c": 21.5, "battery": 70}]
            assert hub.last_line_at >= noted

            writer.close()
            await writer.wait_closed()
        finally:
            hub.server.close()
            await hub.server.wait_closed()
            plugin._SERVERS.clear()

    asyncio.run(go())
