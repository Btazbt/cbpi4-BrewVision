#!/usr/bin/env python3
"""Unit tests that do not need a BrewVision, BlueZ, or CraftBeerPi."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import json
import logging
import os
import py_compile
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

import brewvision_collector
from brewvision_collector import (
    close_push_sock,
    configure_push_target,
    enqueue_push,
    handle_temp_bytes,
    parse_args,
    start_push_writer,
    stop_push_writer,
)
from cbpi4_BrewVision.hub import _Hub, _SERVERS, acquire, shutdown_all_hubs
from cbpi4_BrewVision.logic import (
    BACKOFF_MAX,
    BACKOFF_MIN,
    PLACEHOLDER_MAC,
    TEMP_MAX_C,
    TEMP_MIN_C,
    BatteryState,
    ReadingState,
    accepted_temp_c,
    as_float,
    decode_temp_c,
    ingest_temp,
    macs_match,
    next_backoff,
    plan_retry,
    should_publish,
    temp_in_range,
    validate_mac,
)

ROOT = Path(__file__).resolve().parent
# Built at runtime so this file does not contain the contiguous personal MAC.
_PERSONAL = "D0" + ":B5:C2:AE:6B:3A"


def _py_files():
    files = [
        ROOT / "brewvision_collector.py",
        ROOT / "test_brewvision.py",
        ROOT / "test_brewvision_logic.py",
        ROOT / "setup.py",
    ]
    files.extend(sorted((ROOT / "cbpi4_BrewVision").glob("*.py")))
    return files


def _free_port(host="127.0.0.1"):
    sock = socket.socket()
    sock.bind((host, 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class LogicTests(unittest.TestCase):
    def test_temperature_bounds_are_inclusive(self):
        self.assertTrue(temp_in_range(TEMP_MIN_C))
        self.assertTrue(temp_in_range(TEMP_MAX_C))
        self.assertTrue(temp_in_range(0))
        self.assertTrue(temp_in_range(25.4))
        self.assertTrue(temp_in_range("25.5"))
        self.assertFalse(temp_in_range(TEMP_MIN_C - 0.01))
        self.assertFalse(temp_in_range(TEMP_MAX_C + 0.01))
        self.assertFalse(temp_in_range(250))
        self.assertFalse(temp_in_range(float("nan")))
        self.assertFalse(temp_in_range(float("inf")))
        self.assertFalse(temp_in_range(None))
        self.assertFalse(temp_in_range(True))
        self.assertFalse(temp_in_range("hot"))

    def test_accepted_and_decoded_samples(self):
        self.assertEqual(accepted_temp_c(-5), -5.0)
        self.assertEqual(accepted_temp_c(110), 110.0)
        self.assertEqual(accepted_temp_c("25.4"), 25.4)
        self.assertIsNone(accepted_temp_c(111))
        self.assertIsNone(accepted_temp_c(-6))
        self.assertIsNone(accepted_temp_c(True))
        self.assertEqual(decode_temp_c(bytes([25, 4])), 25.4)
        self.assertEqual(decode_temp_c(bytearray([110, 0])), 110.0)
        self.assertEqual(decode_temp_c(bytes([0, 0])), 0.0)
        self.assertIsNone(decode_temp_c(bytes([111, 0])))
        self.assertIsNone(decode_temp_c(bytes([110, 1])))
        self.assertIsNone(decode_temp_c(bytes([25])))
        self.assertIsNone(decode_temp_c(b""))
        self.assertIsNone(decode_temp_c(None))

    def test_corrupt_sample_does_not_refresh_stale_timer(self):
        state = ReadingState()
        temp, publish, last = ingest_temp(state, 111, 0, 2, 0)
        self.assertIsNone(temp)
        self.assertFalse(publish)
        self.assertEqual(last, 0)
        self.assertIsNone(state.last_reading)
        self.assertFalse(state.clear_if_stale(100, 20))

        temp, publish, last = ingest_temp(state, 20, 0, 2, 0)
        self.assertEqual(temp, 20.0)
        self.assertTrue(publish)
        temp, publish, last = ingest_temp(state, 21, 1, 2, last)
        self.assertEqual(temp, 21.0)
        self.assertFalse(publish)
        self.assertEqual(state.last_reading, 1.0)
        self.assertFalse(state.clear_if_stale(20.9, 20))
        self.assertTrue(state.clear_if_stale(21.0, 20))
        # A new sample after the clear is published even inside the interval.
        temp, publish, last = ingest_temp(state, 22, 21.5, 30, last)
        self.assertEqual((temp, publish), (22.0, True))
        self.assertFalse(state.stale)

    def test_stale_watchdog_boundaries(self):
        state = ReadingState()
        self.assertFalse(state.clear_if_stale(100, 20))
        state.mark_fresh(0)
        self.assertFalse(state.clear_if_stale(19.999, 20))
        self.assertTrue(state.clear_if_stale(20, 20))
        self.assertFalse(state.clear_if_stale(50, 20))
        state.mark_fresh(50)
        self.assertTrue(state.clear_if_stale(70, 20))
        state.mark_fresh(0)
        self.assertFalse(state.clear_if_stale(100, 0))
        self.assertFalse(state.clear_if_stale(100, -1))
        armed = ReadingState()
        armed.arm(0)
        self.assertFalse(armed.clear_if_stale(19, 20))
        self.assertTrue(armed.clear_if_stale(20, 20))
        temp, publish, _last = ingest_temp(armed, 18.5, 21, 30, 0)
        self.assertEqual((temp, publish), (18.5, True))

    def test_backoff_caps_and_resets(self):
        self.assertEqual(plan_retry(BACKOFF_MIN, False), (2.0, 4.0))
        self.assertEqual(plan_retry(4, False), (4.0, 8.0))
        self.assertEqual(plan_retry(8, False), (8.0, 16.0))
        self.assertEqual(plan_retry(16, False), (16.0, BACKOFF_MAX))
        self.assertEqual(plan_retry(BACKOFF_MAX, False), (BACKOFF_MAX, BACKOFF_MAX))
        self.assertEqual(plan_retry(16, True), (BACKOFF_MIN, BACKOFF_MIN))
        self.assertEqual(plan_retry(0, False), (BACKOFF_MIN, 4.0))
        self.assertEqual(next_backoff(2, True), BACKOFF_MIN)
        delay = BACKOFF_MIN
        seen = []
        for _ in range(8):
            sleep_for, delay = plan_retry(delay, False)
            seen.append(sleep_for)
        self.assertEqual(seen, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0, 30.0])

    def test_mac_required_and_placeholder_rejected(self):
        self.assertEqual(validate_mac("aa-bb-cc-dd-ee-ff"), "AA:BB:CC:DD:EE:FF")
        self.assertEqual(validate_mac("  aa:bb:cc:dd:ee:ff  "), "AA:BB:CC:DD:EE:FF")
        for bad in ("", "   ", None, PLACEHOLDER_MAC, "##-##-##-##-##-##", "AA:BB:CC:DD:EE", "not-a-mac"):
            with self.assertRaises(ValueError) as caught:
                validate_mac(bad)
            if not bad or str(bad).strip(" -:#") == "" or (bad and "#" in str(bad)):
                self.assertIn("placeholder", str(caught.exception).lower())
        self.assertTrue(macs_match("aa-bb-cc-dd-ee-ff", "AA:BB:CC:DD:EE:FF"))
        self.assertFalse(macs_match("AA:BB:CC:DD:EE:FF", "AA:BB:CC:DD:EE:00"))
        self.assertFalse(macs_match("", "AA:BB:CC:DD:EE:FF"))
        self.assertFalse(macs_match(PLACEHOLDER_MAC, PLACEHOLDER_MAC))
        self.assertFalse(macs_match(None, "AA:BB:CC:DD:EE:FF"))

    def test_battery_starts_unknown_and_accepts_zero(self):
        state = BatteryState()
        self.assertIsNone(state.value)
        self.assertEqual(state.consider(0, 0, 30), "push")
        self.assertEqual(state.value, 0)
        self.assertEqual(state.consider(0, 1, 30), "throttled")
        self.assertEqual(state.value, 0)
        self.assertEqual(state.consider(15, 10, 30), "throttled")
        self.assertEqual(state.value, 15)
        self.assertEqual(state.consider(15, 40, 30), "push")
        self.assertEqual(state.consider(-1, 100, 30), "invalid")
        self.assertEqual(state.value, 15)
        self.assertEqual(state.consider(101, 100, 30), "invalid")
        self.assertEqual(state.consider(True, 100, 30), "invalid")
        self.assertEqual(state.consider(None, 100, 30), "invalid")
        self.assertEqual(state.consider("86.5", 100, 30), "invalid")
        self.assertEqual(state.consider(50.5, 100, 30), "invalid")
        self.assertEqual(state.consider("86", 100, 30), "push")
        self.assertEqual(state.value, 86)
        self.assertEqual(state.consider(50.0, 130, 30), "push")
        self.assertEqual(state.value, 50)

    def test_small_helpers(self):
        self.assertEqual(as_float("", 20), 20.0)
        self.assertEqual(as_float(None, 3), 3.0)
        self.assertEqual(as_float("3.5", 0), 3.5)
        self.assertEqual(as_float("nope", 4), 4.0)
        self.assertFalse(should_publish(1, 0, 2))
        self.assertTrue(should_publish(2, 0, 2))
        self.assertTrue(should_publish(5, 0, 2))


class ParseArgsTests(unittest.TestCase):
    def _parse(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            try:
                ns = parse_args(argv)
            except SystemExit as exc:
                return None, exc.code, buf.getvalue()
        return ns, None, buf.getvalue()

    def test_mac_is_required(self):
        ns, code, err = self._parse([])
        self.assertIsNone(ns)
        self.assertEqual(code, 2)
        self.assertIn("required", err.lower())
        self.assertIn("placeholder", err.lower())

    def test_placeholder_and_garbage_rejected(self):
        for argv in ([PLACEHOLDER_MAC], ["##-##-##-##-##-##"], ["nope"], ["--mac", PLACEHOLDER_MAC]):
            ns, code, err = self._parse(argv)
            self.assertIsNone(ns, argv)
            self.assertEqual(code, 2)
            self.assertTrue("placeholder" in err.lower() or "invalid" in err.lower(), err)

    def test_positional_and_flags(self):
        ns, code, _err = self._parse(["aa-bb-cc-dd-ee-ff", "127.0.0.1", "5601"])
        self.assertIsNone(code)
        self.assertEqual(ns.mac, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(ns.host, "127.0.0.1")
        self.assertEqual(ns.port, 5601)
        self.assertFalse(ns.force_legacy)
        self.assertFalse(ns.unpair)

        ns, code, _err = self._parse([
            "--force-legacy",
            "--unpair",
            "--mac",
            "aa:bb:cc:dd:ee:ff",
            "--host",
            "127.0.0.1",
            "--port",
            "5599",
        ])
        self.assertIsNone(code)
        self.assertEqual(ns.mac, "AA:BB:CC:DD:EE:FF")
        self.assertTrue(ns.force_legacy)
        self.assertTrue(ns.unpair)
        self.assertEqual((ns.host, ns.port), ("127.0.0.1", 5599))

    def test_mismatched_mac_rejected(self):
        ns, code, err = self._parse(["--mac", "aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:00"])
        self.assertIsNone(ns)
        self.assertEqual(code, 2)
        self.assertIn("do not match", err)


class HubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await shutdown_all_hubs()

    async def test_concurrent_ensure_starts_once(self):
        port = _free_port()
        hub = _Hub("127.0.0.1", port)
        calls = []
        real = asyncio.start_server

        async def wrapped(*args, **kwargs):
            calls.append(1)
            await asyncio.sleep(0.05)
            return await real(*args, **kwargs)

        asyncio.start_server = wrapped
        try:
            await asyncio.gather(hub.ensure(), hub.ensure())
            self.assertEqual(calls, [1])
            self.assertIsNotNone(hub.server)
            self.assertEqual(len(hub.server.sockets), 1)
        finally:
            asyncio.start_server = real
            await hub.close()

    async def test_concurrent_ensure_failure_is_not_success(self):
        port = _free_port()
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
        hub = _Hub("127.0.0.1", port)
        try:
            results = await asyncio.gather(hub.ensure(), hub.ensure(), return_exceptions=True)
            self.assertTrue(all(isinstance(item, OSError) for item in results), results)
            self.assertIsNone(hub.server)
        finally:
            blocker.close()
            await blocker.wait_closed()
            await hub.close()

    async def test_ensure_retries_after_bind_failure(self):
        port = _free_port()

        async def on_msg(msg):
            return None

        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
        try:
            with self.assertRaises(OSError):
                await acquire("127.0.0.1", port, on_msg)
        finally:
            blocker.close()
            await blocker.wait_closed()
        hub = await acquire("127.0.0.1", port, on_msg)
        self.assertIsNotNone(hub.server)
        await hub.release(on_msg)
        self.assertIsNone(hub.server)
        self.assertNotIn(("127.0.0.1", port), _SERVERS)

    async def test_listener_stays_until_last_subscriber_and_dispatches(self):
        port = _free_port()
        seen = []

        async def on_a(msg):
            seen.append(("a", msg))

        async def on_b(msg):
            seen.append(("b", msg))

        hub_a = await acquire("127.0.0.1", port, on_a)
        hub_b = await acquire("127.0.0.1", port, on_b)
        self.assertIs(hub_a, hub_b)
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b'{"mac":"AA:BB:CC:DD:EE:FF","temp_c":20}\n')
        await writer.drain()
        for _ in range(40):
            if len(seen) >= 2:
                break
            await asyncio.sleep(0.05)
        writer.close()
        await writer.wait_closed()
        self.assertEqual(
            seen,
            [
                ("a", {"mac": "AA:BB:CC:DD:EE:FF", "temp_c": 20}),
                ("b", {"mac": "AA:BB:CC:DD:EE:FF", "temp_c": 20}),
            ],
        )
        await hub_a.release(on_a)
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await writer.wait_closed()
        await hub_a.release(on_b)
        with self.assertRaises(OSError):
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout=0.5)
        self.assertNotIn(("127.0.0.1", port), _SERVERS)

    async def test_wildcard_bind_warns_and_loopback_does_not(self):
        try:
            port = _free_port("0.0.0.0")
        except OSError:
            self.skipTest("cannot bind 0.0.0.0")
        hub_logger = logging.getLogger("cbpi4_BrewVision.hub")
        previous = hub_logger.level
        hub_logger.setLevel(logging.WARNING)
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = _Capture()
        hub_logger.addHandler(handler)
        try:
            with self.assertLogs("cbpi4_BrewVision.hub", level="WARNING") as captured:
                hub = _Hub("0.0.0.0", port)
                await hub.ensure()
            await hub.close()
            self.assertTrue(any("no authentication" in line for line in captured.output))
            records.clear()
            loopback = _Hub("127.0.0.1", _free_port())
            await loopback.ensure()
            await loopback.close()
            self.assertFalse(any("no authentication" in rec.getMessage() for rec in records))
        finally:
            hub_logger.removeHandler(handler)
            hub_logger.setLevel(previous)


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        brewvision_collector._stop = None

    async def _run(self, results, force_legacy, unpair):
        calls = []
        slept = []
        planned = list(results)

        async def fake_attempt(mac, prep, do_unpair):
            calls.append((prep, do_unpair))
            return planned.pop(0)

        async def fast_sleep(seconds):
            slept.append(seconds)
            return False

        original_attempt = brewvision_collector.one_attempt
        original_sleep = brewvision_collector._sleep_or_stop
        brewvision_collector.one_attempt = fake_attempt
        brewvision_collector._sleep_or_stop = fast_sleep
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                await brewvision_collector.reconnect_loop(
                    "AA:BB:CC:DD:EE:FF", force_legacy, unpair
                )
        finally:
            brewvision_collector.one_attempt = original_attempt
            brewvision_collector._sleep_or_stop = original_sleep
        return calls, slept

    async def test_failures_back_off_without_power_cycle(self):
        calls, slept = await self._run(
            ["failed", "monitored", "stopped"], False, False
        )
        self.assertEqual(
            calls,
            [("gentle", False), ("none", False), ("none", False)],
        )
        self.assertEqual(slept, [BACKOFF_MIN, BACKOFF_MIN])

    async def test_pair_failure_resets_once(self):
        calls, slept = await self._run(
            ["need-recover", "failed", "stopped"], False, False
        )
        self.assertEqual(calls[0], ("gentle", False))
        self.assertEqual(calls[1], ("legacy", True))
        self.assertEqual(calls[2], ("none", False))
        self.assertNotIn(("legacy", True), calls[2:])
        self.assertEqual(slept, [BACKOFF_MIN])

    async def test_explicit_flags_apply_once(self):
        calls, _slept = await self._run(["failed", "stopped"], True, True)
        self.assertEqual(calls, [("legacy", True), ("none", False)])


class PushTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await stop_push_writer()
        close_push_sock()
        brewvision_collector.LAST_BATTERY = None
        brewvision_collector.SCRIPT_START = None

    async def test_notification_callback_does_not_block_on_socket(self):
        port = _free_port()
        got = asyncio.Event()
        lines = []

        async def handler(reader, writer):
            line = await reader.readline()
            lines.append(line)
            got.set()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", port)
        configure_push_target("127.0.0.1", port, "AA:BB:CC:DD:EE:FF")
        brewvision_collector.LAST_BATTERY = 80
        start_push_writer()
        real_create = socket.create_connection

        def slow_create(*args, **kwargs):
            time.sleep(0.25)
            return real_create(*args, **kwargs)

        socket.create_connection = slow_create
        stdout = io.StringIO()
        try:
            box = {}

            def callback():
                started = time.monotonic()
                box["ok"] = handle_temp_bytes(bytes([25, 4]), "bluez")
                box["elapsed"] = time.monotonic() - started
                box["rejected"] = handle_temp_bytes(bytes([111, 0]), "bluez")

            with contextlib.redirect_stdout(stdout):
                worker = threading.Thread(target=callback)
                worker.start()
                worker.join(timeout=2.0)
                self.assertFalse(worker.is_alive())
                self.assertTrue(box["ok"])
                self.assertFalse(box["rejected"])
                self.assertLess(box["elapsed"], 0.15)
                await asyncio.wait_for(got.wait(), 2.0)
        finally:
            socket.create_connection = real_create
            await stop_push_writer()
            server.close()
            await server.wait_closed()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0].decode())
        self.assertEqual(payload["mac"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(payload["temp_c"], 25.4)
        self.assertEqual(payload["battery"], 80)
        self.assertIsNone(brewvision_collector._push_sock)

    async def test_enqueue_without_writer_is_safe(self):
        brewvision_collector._loop = None
        brewvision_collector._push_queue = None
        enqueue_push({"temp_c": 1})
        close_push_sock()
        close_push_sock()


class SourceTests(unittest.TestCase):
    def test_personal_mac_is_gone(self):
        banned = [
            _PERSONAL.lower(),
            _PERSONAL.lower().replace(":", "_"),
            _PERSONAL.lower().replace(":", ""),
        ]
        offenders = []
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [name for name in dirnames if name not in (".git", "__pycache__")]
            for name in filenames:
                path = Path(dirpath) / name
                try:
                    text = path.read_text(encoding="utf-8").lower()
                except (UnicodeDecodeError, OSError):
                    continue
                for needle in banned:
                    if needle in text:
                        offenders.append("%s contains %s" % (path, needle))
        self.assertEqual(offenders, [])

    def test_py38_syntax_and_compiles(self):
        match = getattr(ast, "Match", None)
        for path in _py_files():
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            has_future = False
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                    has_future = any(alias.name == "annotations" for alias in node.names)
            for node in ast.walk(tree):
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                    self.fail("%s uses '|' (not valid as a union on Python 3.8)" % path)
                if match is not None and isinstance(node, match):
                    self.fail("%s uses match (Python 3.10+)" % path)
                if not has_future and isinstance(node, ast.Subscript):
                    value = node.value
                    if isinstance(value, ast.Name) and value.id in ("list", "dict", "set", "tuple", "type"):
                        # Runtime subscripts of builtins fail on 3.8. Annotations in a
                        # future-annotations file are not evaluated.
                        if not _is_annotation(node, tree):
                            self.fail("%s subscripts %s at runtime" % (path, value.id))
            if path.name == "brewvision_collector.py":
                self.assertFalse(
                    has_future,
                    "future annotations would break dbus-next signature strings",
                )
            with tempfile.TemporaryDirectory() as tmp:
                py_compile.compile(str(path), cfile=str(Path(tmp) / "out.pyc"), doraise=True)

    def test_dbus_agent_signatures_stay_plain_strings(self):
        tree = ast.parse((ROOT / "brewvision_collector.py").read_text(encoding="utf-8"))
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "RequestPinCode":
                ann = node.args.args[1].annotation
                self.assertIsInstance(ann, ast.Constant)
                self.assertEqual(ann.value, "o")
                self.assertIsInstance(node.returns, ast.Constant)
                self.assertEqual(node.returns.value, "s")
                found = True
        self.assertTrue(found)

    def test_collector_resets_are_opt_in(self):
        text = (ROOT / "brewvision_collector.py").read_text(encoding="utf-8")
        self.assertIn('if prep == "legacy":\n        force_legacy_pairing()', text)
        self.assertEqual(text.count("\n        force_legacy_pairing()\n"), 1)
        self.assertEqual(text.count("await remove_device("), 1)
        self.assertIn("async def reconnect_loop", text)
        self.assertIn("def enqueue_push", text)
        self.assertIn("BATTERY_POLL_S", text)
        self.assertIn("NOTIFY_SILENCE_S", text)
        self.assertIn("--force-legacy", text)
        self.assertIn("--unpair", text)
        self.assertNotIn("DEFAULT_MAC", text)
        self.assertIn("close_push_sock", text)

    def test_plugin_contract_in_source(self):
        package = (ROOT / "cbpi4_BrewVision" / "__init__.py").read_text(encoding="utf-8")
        text = (ROOT / "cbpi4_BrewVision" / "sensor.py").read_text(encoding="utf-8")
        self.assertIn("from __future__ import annotations", package)
        self.assertIn("from __future__ import annotations", text)
        self.assertIn("def setup", package)
        self.assertIsNotNone(__import__("re").search(r'logger\.debug\(\s*"BrewVision %s -> %s %s"', text))
        self.assertIsNone(__import__("re").search(r'logger\.info\(\s*"BrewVision %s -> %s %s"', text))
        self.assertIn("Stale Timeout", text)
        self.assertIn('default_value="127.0.0.1"', text)
        tree = ast.parse(text)
        init = _function(tree, "BrewVisionBattery", "__init__")
        self.assertTrue(_assigns_attr_none(init, "value"))
        sensor_init = _function(tree, "BrewVisionSensor", "__init__")
        self.assertFalse(_assigns_attr_none(sensor_init, "value"))

    def test_readme_documents_bind_risk_and_placeholder(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()
        self.assertIn("no authentication", readme)
        self.assertIn("0.0.0.0", readme)
        self.assertIn("##:##:##:##:##:##", readme)
        self.assertIn("--force-legacy", readme)
        self.assertIn("--unpair", readme)
        self.assertIn("stale", readme)


def _function(tree, class_name, fn_name):
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn_name:
                    return item
    raise AssertionError("%s.%s not found" % (class_name, fn_name))


def _assigns_attr_none(fn, attr):
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Attribute) and target.attr == attr:
                if isinstance(node.value, ast.Constant) and node.value.value is None:
                    return True
    return False


def _is_annotation(node, tree):
    """True when ``node`` sits inside a type annotation."""
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    current = node
    while current in parents:
        parent = parents[current]
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.AnnAssign, ast.arg)):
            return True
        current = parent
    return False


if __name__ == "__main__":
    unittest.main()
