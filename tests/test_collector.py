"""Collector helpers that do not open Bluetooth."""

import json
import socket

import pytest

from cbpi4_BrewVision import collector


def test_c_to_f_and_elapsed_format():
    assert collector.c_to_f(0) == 32
    assert collector.c_to_f(100) == 212
    assert collector.format_elapsed(0) == "0:00"
    assert collector.format_elapsed(65.9) == "1:05"
    assert collector.format_elapsed(3661) == "1:01:01"


def test_run_cmd_captures_output_and_missing_binary():
    rc, out, err = collector.run_cmd([collector.sys.executable, "-c", "print('hi')"])
    assert rc == 0
    assert out == "hi"
    assert err == ""

    rc, out, err = collector.run_cmd(["brewvision-not-a-real-command"])
    assert rc == -1
    assert out == ""
    assert err == "not found"


def test_force_legacy_pairing_uses_btmgmt_without_running_it(monkeypatch):
    calls = []

    def fake(args, timeout=8):
        calls.append(args)
        if "sc" in args:
            return 1, "", "fail"
        return 0, "ok", ""

    monkeypatch.setattr(collector, "run_cmd", fake)
    assert collector.force_legacy_pairing() is False
    assert ["sudo", "btmgmt", "-i", "hci0", "sc", "off"] in calls

    calls.clear()

    def ok(args, timeout=8):
        calls.append(args)
        return 0, "ok", ""

    monkeypatch.setattr(collector, "run_cmd", ok)
    assert collector.force_legacy_pairing() is True


def test_print_temp_parses_bytes(monkeypatch, capsys):
    pushed = {}

    def capture(extra=None):
        pushed.clear()
        pushed.update(extra or {})

    monkeypatch.setattr(collector, "push", capture)
    collector.SCRIPT_START = None
    collector.print_temp(bytes([25, 4]))
    assert pushed == {"temp_c": 25.4}
    assert "25.4" in capsys.readouterr().out

    collector.print_temp(b"\x01")
    assert pushed == {"temp_c": 25.4}


def test_push_is_queued_and_writer_sends_one_json_line():
    """push() must not open the socket itself; the writer task does."""
    import asyncio
    import time

    async def scenario():
        received = {}

        async def handler(reader, writer):
            received["data"] = await reader.readline()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        saved = (
            collector._push_sock,
            collector._push_queue,
            collector._push_task,
            collector._loop,
            collector.PUSH_HOST,
            collector.PUSH_PORT,
            collector.CURRENT_MAC,
            collector.LAST_BATTERY,
        )
        real_create = socket.create_connection

        def slow_create(*args, **kwargs):
            time.sleep(0.2)
            return real_create(*args, **kwargs)

        socket.create_connection = slow_create
        try:
            collector.configure_push_target("127.0.0.1", port, "AA:BB:CC:DD:EE:FF")
            collector.LAST_BATTERY = 86
            collector.start_push_writer()
            started = time.monotonic()
            collector.push({"temp_c": 25.4})
            assert time.monotonic() - started < 0.15
            for _ in range(40):
                if "data" in received:
                    break
                await asyncio.sleep(0.05)
            assert json.loads(received["data"].decode()) == {
                "mac": "AA:BB:CC:DD:EE:FF",
                "temp_c": 25.4,
                "battery": 86,
            }
        finally:
            socket.create_connection = real_create
            await collector.stop_push_writer()
            server.close()
            await server.wait_closed()
            (
                collector._push_sock,
                collector._push_queue,
                collector._push_task,
                collector._loop,
                collector.PUSH_HOST,
                collector.PUSH_PORT,
                collector.CURRENT_MAC,
                collector.LAST_BATTERY,
            ) = saved

    asyncio.run(scenario())


def test_main_parses_destination_and_requires_a_real_mac(monkeypatch):
    saved = (collector.PUSH_HOST, collector.PUSH_PORT)

    def fake_run(coro):
        coro.close()

    monkeypatch.setattr(collector.asyncio, "run", fake_run)
    try:
        collector.main(["AA:BB:CC:DD:EE:FF", "10.1.2.3", "5601"])
        assert collector.PUSH_HOST == "10.1.2.3"
        assert collector.PUSH_PORT == 5601
        with pytest.raises(SystemExit):
            collector.main([])
        with pytest.raises(SystemExit):
            collector.main(["##:##:##:##:##:##"])
    finally:
        collector.PUSH_HOST, collector.PUSH_PORT = saved


@pytest.mark.skip(
    reason="Requires a powered-on BrewVision thermometer, BlueZ, and bleak/dbus-next"
)
def test_live_collector_bluetooth_session():
    """Pairing and notifications stay on the Pi. CI covers the parse and push helpers."""
