"""systemd unit install: rendering, idempotency, sudo -n, and no systemd.

subprocess and the unit file are mocked. These tests do not talk to a real
systemctl or write /etc.
"""

import os
import stat
import subprocess
import threading
import time

import pytest

from cbpi4_BrewVision import collector, service


MAC = "AA:BB:CC:DD:EE:FF"
OTHER_MAC = "11:22:33:44:55:66"
EXECUTABLE = "/opt/venv/bin/brewvision-collector"


def _completed(cmd, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, code, stdout, stderr)


@pytest.fixture
def unit_path(tmp_path, monkeypatch):
    path = tmp_path / "brewvision-collector.service"
    monkeypatch.setattr(service, "UNIT_PATH", str(path))
    monkeypatch.setattr(service, "systemd_present", lambda: True)
    return path


def test_render_unit_matches_the_service_contract():
    text = service.render_unit(EXECUTABLE, "aa-bb-cc-dd-ee-ff", "127.0.0.1", 5599, "bt")
    assert text == (
        "[Unit]\n"
        "Description=BrewVision collector\n"
        "After=bluetooth.target craftbeerpi.service\n"
        "Wants=bluetooth.target\n"
        "\n"
        "[Service]\n"
        "User=bt\n"
        "ExecStart=%s --mac %s --host 127.0.0.1 --port 5599\n"
        "Restart=always\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n" % (EXECUTABLE, MAC)
    )
    assert "sudo" not in text
    assert service.manual_install_command(MAC) == (
        "brewvision-collector install-service --mac %s" % MAC
    )
    assert service.manual_install_command(MAC, "10.0.0.2", 5601) == (
        "brewvision-collector install-service --mac %s --host 10.0.0.2 --port 5601" % MAC
    )


def _write_exec(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def _isolate_lookup(monkeypatch, executable, prefix, scripts=None, which=None):
    """Point lookup away from this process's real virtualenv."""
    monkeypatch.setattr(service.sys, "executable", str(executable))
    monkeypatch.setattr(service.sys, "prefix", str(prefix))

    def get_path(*_args, **_kwargs):
        return scripts

    monkeypatch.setattr(service.sysconfig, "get_path", get_path)
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: which if name == "brewvision-collector" else None,
    )


def _symlinked_venv(tmp_path):
    """pipx-style layout: bin/python -> another directory's interpreter.

    The console script lives in the venv bin. A decoy next to the resolved
    interpreter must not be selected. ``which`` is left for the caller.
    """
    venv = tmp_path / "pipx" / "venvs" / "cbpi4"
    bin_dir = venv / "bin"
    bin_dir.mkdir(parents=True)
    resolved_dir = tmp_path / "usr" / "bin"
    resolved_dir.mkdir(parents=True)
    target = _write_exec(resolved_dir / "python3.11")
    python3 = resolved_dir / "python3"
    python3.symlink_to(target.name)
    interpreter = bin_dir / "python"
    interpreter.symlink_to(python3)
    script = _write_exec(bin_dir / "brewvision-collector")
    decoy = _write_exec(resolved_dir / "brewvision-collector")
    return venv, interpreter, script, decoy


def _root_systemctl(monkeypatch, calls):
    def fake_run(cmd, capture_output=True, text=True, timeout=60):
        calls.append(list(cmd))
        assert cmd[0] != "sudo"
        if "is-enabled" in cmd:
            return _completed(cmd, 0, "enabled\n")
        if "is-active" in cmd:
            return _completed(cmd, 0, "active\n")
        return _completed(cmd)

    monkeypatch.setattr(service, "_is_root", lambda: True)
    monkeypatch.setattr(service, "service_user", lambda: "bt")
    monkeypatch.setattr(service.subprocess, "run", fake_run)


def test_executable_prefers_the_interpreter_directory(tmp_path, monkeypatch):
    py = tmp_path / "python"
    py.write_text("#!/bin/sh\n")
    script = _write_exec(tmp_path / "brewvision-collector")
    empty = tmp_path / "empty-prefix"
    empty.mkdir()
    _isolate_lookup(monkeypatch, py, empty, scripts=None, which="/usr/bin/brewvision-collector")
    assert service.collector_executable() == os.path.abspath(script)


def test_executable_falls_back_to_which(tmp_path, monkeypatch):
    py = tmp_path / "python"
    py.write_text("x")
    found = _write_exec(tmp_path / "elsewhere" / "brewvision-collector")
    empty = tmp_path / "empty-prefix"
    empty.mkdir()
    _isolate_lookup(monkeypatch, py, empty, scripts=None, which=str(found))
    assert service.collector_executable() == os.path.abspath(found)


def test_executable_missing_is_an_error(tmp_path, monkeypatch):
    py = tmp_path / "python"
    py.write_text("x")
    empty = tmp_path / "empty-prefix"
    empty.mkdir()
    _isolate_lookup(monkeypatch, py, empty, scripts=None, which=None)
    with pytest.raises(service.ServiceError):
        service.collector_executable()


def test_executable_keeps_the_unresolved_venv_path(tmp_path, monkeypatch):
    """pipx: bin/python points at /usr/bin, and PATH does not contain the venv."""
    venv, interpreter, script, decoy = _symlinked_venv(tmp_path)
    other = _write_exec(tmp_path / "path-bin" / "brewvision-collector")
    scripts = _write_exec(tmp_path / "scripts" / "brewvision-collector")
    _isolate_lookup(
        monkeypatch,
        interpreter,
        venv,
        scripts=str(scripts.parent),
        which=str(other),
    )
    found = service.collector_executable()
    assert found == os.path.abspath(script)
    assert found != os.path.abspath(decoy)
    assert found != os.path.abspath(other)
    assert os.path.dirname(found) == os.path.dirname(os.path.abspath(interpreter))


def test_executable_uses_prefix_bin_then_scripts_then_which_then_resolved(tmp_path, monkeypatch):
    """Later locations are used only when the earlier ones have no script."""
    py_dir = tmp_path / "interp"
    py = _write_exec(py_dir / "python")
    prefix = tmp_path / "venv"
    prefix_script = _write_exec(prefix / "bin" / "brewvision-collector")
    windows_script = _write_exec(prefix / "Scripts" / "brewvision-collector")
    scripts_dir = tmp_path / "configured-scripts"
    scripts_script = _write_exec(scripts_dir / "brewvision-collector")
    which_script = _write_exec(tmp_path / "path-bin" / "brewvision-collector")
    resolved_dir = tmp_path / "usr" / "bin"
    resolved_python = _write_exec(resolved_dir / "python3.11")
    resolved_script = _write_exec(resolved_dir / "brewvision-collector")
    link = py_dir / "python-link"
    link.symlink_to(resolved_python)

    _isolate_lookup(
        monkeypatch, py, prefix, scripts=str(scripts_dir), which=str(which_script)
    )
    assert service.collector_executable() == os.path.abspath(prefix_script)

    prefix_script.unlink()
    assert service.collector_executable() == os.path.abspath(windows_script)

    windows_script.unlink()
    assert service.collector_executable() == os.path.abspath(scripts_script)

    _isolate_lookup(
        monkeypatch, link, prefix, scripts=None, which=str(which_script)
    )
    assert service.collector_executable() == os.path.abspath(which_script)

    _isolate_lookup(monkeypatch, link, prefix, scripts=None, which=None)
    assert service.collector_executable() == os.path.abspath(resolved_script)


def test_cli_install_uses_venv_script_and_leaves_a_matching_unit(unit_path, monkeypatch, capsys):
    venv, interpreter, script, decoy = _symlinked_venv(tmp_path=unit_path.parent)
    _isolate_lookup(monkeypatch, interpreter, venv, scripts=None, which=None)
    calls = []
    _root_systemctl(monkeypatch, calls)

    assert service.run_cli(["install-service", "--mac", MAC]) == 0
    text = unit_path.read_text(encoding="utf-8")
    assert text == service.render_unit(str(script), MAC, "127.0.0.1", 5599, "bt")
    assert os.path.abspath(decoy) not in text
    assert "ExecStart=%s --mac %s --host 127.0.0.1 --port 5599\n" % (script, MAC) in text
    assert any("daemon-reload" in cmd for cmd in calls)
    assert not any("restart" in cmd for cmd in calls)

    calls.clear()
    assert service.run_cli(["install-service", "--mac", MAC]) == 0
    assert unit_path.read_text(encoding="utf-8") == text
    assert calls == [
        ["systemctl", "is-enabled", service.UNIT_NAME],
        ["systemctl", "is-active", service.UNIT_NAME],
    ]
    assert "already installed and running" in capsys.readouterr().out


def test_service_user_prefers_sudo_user_over_root(monkeypatch):
    monkeypatch.setenv("SUDO_USER", "bt")
    monkeypatch.setattr(service.os, "getuid", lambda: 0, raising=False)
    assert service.service_user() == "bt"

    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("USER", "root")
    assert service.service_user() == "root"


def test_install_is_idempotent_and_restarts_only_after_a_change(unit_path, monkeypatch):
    """Non-root install: sudo -n writes the file; a matching unit does not rewrite it."""
    store = {}
    calls = []

    def read_text(path):
        return store.get(path)

    def fake_run(cmd, capture_output=True, text=True, timeout=60):
        calls.append(list(cmd))
        if cmd[:2] == ["sudo", "-n"] and len(cmd) >= 5 and cmd[2] == "cp":
            with open(cmd[3], "r", encoding="utf-8") as handle:
                store[cmd[4]] = handle.read()
            return _completed(cmd)
        if cmd[:2] == ["sudo", "-n"] and cmd[2:][:1] == ["chmod"]:
            return _completed(cmd)
        if "is-enabled" in cmd:
            return _completed(cmd, 0, "enabled\n")
        if "is-active" in cmd:
            return _completed(cmd, 0, "active\n")
        return _completed(cmd)

    monkeypatch.setattr(service, "_read_text", read_text)
    monkeypatch.setattr(service, "_is_root", lambda: False)
    monkeypatch.setattr(service.subprocess, "run", fake_run)

    first = service.install_service(
        MAC, user="bt", executable=EXECUTABLE, noninteractive=True
    )
    assert first.ok is True
    assert first.action == "installed"
    assert store[str(unit_path)] == service.render_unit(
        EXECUTABLE, MAC, "127.0.0.1", 5599, "bt"
    )
    assert calls[0][:2] == ["sudo", "-n"]
    assert "cp" in calls[0]
    assert not any("restart" in cmd for cmd in calls)
    assert any(cmd[:2] == ["sudo", "-n"] and "enable" in cmd and "--now" in cmd for cmd in calls)

    calls.clear()
    second = service.install_service(
        "aa:bb:cc:dd:ee:ff", user="bt", executable=EXECUTABLE, noninteractive=True
    )
    assert second.ok is True
    assert second.action == "unchanged"
    assert calls == [
        ["systemctl", "is-enabled", service.UNIT_NAME],
        ["systemctl", "is-active", service.UNIT_NAME],
    ]
    assert all(cmd[0] != "sudo" for cmd in calls)

    calls.clear()
    updated = service.install_service(
        OTHER_MAC, user="bt", executable=EXECUTABLE, noninteractive=True
    )
    assert updated.ok is True
    assert updated.action == "updated"
    assert OTHER_MAC in store[str(unit_path)]
    assert MAC not in store[str(unit_path)]
    assert any(cmd[:2] == ["sudo", "-n"] and "restart" in cmd for cmd in calls)


def test_root_install_writes_the_unit_file_without_sudo(unit_path, monkeypatch):
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=60):
        calls.append(list(cmd))
        assert cmd[0] != "sudo"
        if "is-enabled" in cmd:
            return _completed(cmd, 0, "enabled\n")
        if "is-active" in cmd:
            return _completed(cmd, 0, "active\n")
        return _completed(cmd)

    monkeypatch.setattr(service, "_is_root", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", fake_run)

    result = service.install_service(
        MAC, user="bt", executable=EXECUTABLE, noninteractive=True
    )
    assert result.action == "installed"
    text = unit_path.read_text(encoding="utf-8")
    assert "User=bt\n" in text
    assert "ExecStart=%s --mac %s --host 127.0.0.1 --port 5599\n" % (EXECUTABLE, MAC) in text
    assert stat.S_IMODE(unit_path.stat().st_mode) == 0o644

    calls.clear()
    again = service.install_service(
        MAC, user="bt", executable=EXECUTABLE, noninteractive=True
    )
    assert again.action == "unchanged"
    assert calls == [
        ["systemctl", "is-enabled", service.UNIT_NAME],
        ["systemctl", "is-active", service.UNIT_NAME],
    ]


def test_sudo_n_password_failure_does_not_raise(unit_path, monkeypatch, caplog, capsys):
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=60):
        calls.append(list(cmd))
        return _completed(cmd, 1, "", "sudo: a password is required")

    monkeypatch.setattr(service, "_is_root", lambda: False)
    monkeypatch.setattr(service.subprocess, "run", fake_run)

    with caplog.at_level("WARNING"):
        result = service.install_service(
            MAC, user="bt", executable=EXECUTABLE, noninteractive=True
        )

    assert result.ok is False
    assert result.action == "failed"
    assert "brewvision-collector install-service --mac %s" % MAC in result.message
    assert calls and calls[0][:2] == ["sudo", "-n"]
    assert not any("restart" in cmd for cmd in calls)
    assert unit_path.exists() is False
    assert any("install-service --mac %s" % MAC in rec.message for rec in caplog.records)
    assert capsys.readouterr().out == ""


def test_non_systemd_skips_install_without_subprocess(monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise AssertionError("subprocess should not run when systemd is absent")

    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.os.path, "isdir", lambda path: False)
    assert service.systemd_present() is False

    monkeypatch.setattr(service, "systemd_present", lambda: False)
    monkeypatch.setattr(service.subprocess, "run", boom)
    with caplog.at_level("WARNING"):
        result = service.install_service(
            MAC, user="bt", executable=EXECUTABLE, noninteractive=True
        )
    assert result.ok is False
    assert result.action == "skipped"
    assert "systemd is not available" in result.message
    assert "brewvision-collector install-service --mac %s" % MAC in result.message
    assert any("install-service --mac %s" % MAC in rec.message for rec in caplog.records)


def test_systemd_present_is_false_off_linux(monkeypatch):
    monkeypatch.setattr(service.sys, "platform", "darwin")
    assert service.systemd_present() is False


def test_cli_keeps_mac_host_port_and_does_not_start_bluetooth(monkeypatch):
    seen = {}

    def fake(mac, host, port, user=None, executable=None, noninteractive=False):
        seen["call"] = (mac, host, port, noninteractive)
        return service.ServiceResult(True, "installed", "ok")

    def boom(coro):
        raise AssertionError("asyncio.run should not start the collector")

    monkeypatch.setattr(service, "install_service", fake)
    monkeypatch.setattr(collector.asyncio, "run", boom)

    assert service.run_cli(["install-service", MAC, "10.1.2.3", "5601"]) == 0
    assert seen["call"] == (MAC, "10.1.2.3", 5601, False)

    seen.clear()
    with pytest.raises(SystemExit) as exc:
        collector.main(["--install-service", "--mac", MAC, "--host", "10.1.2.3", "--port", "5601"])
    assert exc.value.code == 0
    assert seen["call"] == (MAC, "10.1.2.3", 5601, False)

    assert service.run_cli(["install-service", "--mac", "##:##:##:##:##:##"]) == 2
    assert service.run_cli(["--install-service", "--uninstall-service"]) == 2

    removed = {}
    monkeypatch.setattr(
        service,
        "uninstall_service",
        lambda noninteractive=False: removed.setdefault(
            "ok", service.ServiceResult(True, "removed", "gone")
        ),
    )
    assert service.run_cli(["uninstall-service"]) == 0
    assert removed["ok"].action == "removed"


def test_manual_collector_arguments_still_parse(monkeypatch):
    """install-service is not treated as a MAC. The old positional form still works."""
    def fake_run(coro):
        coro.close()

    monkeypatch.setattr(collector.asyncio, "run", fake_run)
    saved = (collector.PUSH_HOST, collector.PUSH_PORT)
    try:
        collector.main([MAC, "10.1.2.3", "5601"])
        assert collector.PUSH_HOST == "10.1.2.3"
        assert collector.PUSH_PORT == 5601
    finally:
        collector.PUSH_HOST, collector.PUSH_PORT = saved


def test_uninstall_removes_an_existing_unit(unit_path, monkeypatch):
    unit_path.write_text("old\n", encoding="utf-8")
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=60):
        calls.append(list(cmd))
        if cmd[:2] == ["sudo", "-n"] and "rm" in cmd:
            try:
                os.remove(cmd[-1])
            except FileNotFoundError:
                pass
        return _completed(cmd)

    monkeypatch.setattr(service, "_is_root", lambda: False)
    monkeypatch.setattr(service.subprocess, "run", fake_run)
    result = service.uninstall_service(noninteractive=True)
    assert result.ok is True
    assert result.action == "removed"
    assert unit_path.exists() is False
    assert any("disable" in cmd and "--now" in cmd for cmd in calls)
    assert any("daemon-reload" in cmd for cmd in calls)

    calls.clear()
    again = service.uninstall_service(noninteractive=True)
    assert again.ok is True
    assert again.action == "absent"
