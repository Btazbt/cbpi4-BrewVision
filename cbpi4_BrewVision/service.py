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
"""Install brewvision-collector as a systemd service.

The unit runs the console script from the current virtualenv. pipx's
``bin/python`` is a symlink to the system interpreter, so the script is
taken from the unresolved interpreter path before any resolved path.
pip has no post-install hook, so installation is this command and the
CraftBeerPi startup hook.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from .logic import PLACEHOLDER_MAC, validate_mac

logger = logging.getLogger(__name__)

UNIT_NAME = "brewvision-collector.service"
UNIT_PATH = "/etc/systemd/system/brewvision-collector.service"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5599

_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]+$")
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")
_QUERY_VERBS = {"is-active", "is-enabled", "is-failed", "show", "status", "cat"}
_COMMANDS = ("install-service", "uninstall-service")


class ServiceError(Exception):
    """The collector program or the service user cannot be determined."""


class ServiceResult(object):
    """Outcome of install or uninstall. ``ok`` is False when the caller should exit 1."""

    def __init__(self, ok, action, message):
        self.ok = bool(ok)
        self.action = action
        self.message = message

    def __repr__(self):
        return "ServiceResult(ok=%r, action=%r, message=%r)" % (
            self.ok,
            self.action,
            self.message,
        )


def service_requested(argv):
    """True when argv is an install/uninstall request, not a collector MAC."""
    if not argv:
        return False
    if argv[0] in _COMMANDS:
        return True
    if "--install-service" in argv or "--uninstall-service" in argv:
        return True
    return False


def systemd_present():
    """True when this process can talk to systemd on Linux."""
    if not str(sys.platform).startswith("linux"):
        return False
    try:
        if not os.path.isdir("/run/systemd/system"):
            return False
    except OSError:
        return False
    return shutil.which("systemctl") is not None


def _valid_user(name):
    return bool(name) and _USER_RE.match(name) is not None


def service_user():
    """User the service should run as.

    Prefer ``SUDO_USER`` when the command was started with sudo, so the unit
    does not run as root just because installing it required root. Otherwise
    use the real uid. Root is used only when that is the account running the
    command.
    """
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    if _valid_user(sudo_user) and sudo_user != "root":
        return sudo_user
    uid_func = getattr(os, "getuid", None)
    if uid_func is not None:
        try:
            import pwd
            name = pwd.getpwuid(uid_func()).pw_name
        except (ImportError, KeyError, OSError, AttributeError):
            name = ""
        if _valid_user(name) and name != "root":
            return name
        if name == "root":
            return "root"
    for key in ("USER", "LOGNAME"):
        name = os.environ.get(key, "").strip()
        if _valid_user(name) and name != "root":
            return name
    return "root"


def _usable_script(path):
    """Absolute path of an executable file, keeping symlinks in the path.

    ``os.path.abspath`` does not resolve symlinks. A pipx console script has
    to stay under ``.../venvs/cbpi4/bin`` even when ``bin/python`` points at
    ``/usr/bin/python3``.
    """
    if not path:
        return None
    try:
        candidate = os.path.abspath(os.fspath(path))
    except (TypeError, ValueError):
        return None
    try:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    except OSError:
        return None
    return None


def _collector_candidates():
    """Paths that may hold this environment's brewvision-collector script.

    Order matters. Resolving ``sys.executable`` first follows pipx's
    ``bin/python`` symlink into ``/usr/bin``, and systemd does not put the
    virtualenv ``bin`` on ``PATH``, so ``shutil.which`` cannot recover.
    """
    name = "brewvision-collector"
    executable = Path(sys.executable)
    # Unresolved interpreter directory. Do not call Path.resolve() here.
    yield executable.parent / name
    prefix = Path(sys.prefix)
    yield prefix / "bin" / name
    yield prefix / "Scripts" / name
    scripts = sysconfig.get_path("scripts")
    if scripts:
        yield Path(scripts) / name
    found = shutil.which(name)
    if found:
        yield found
    try:
        resolved = executable.resolve()
    except OSError:
        return
    yield resolved.parent / name


def collector_executable():
    """Absolute path of this environment's brewvision-collector script.

    Search order, first hit wins:

    1. Next to ``sys.executable``, without resolving symlinks.
    2. ``sys.prefix/bin``, then ``sys.prefix/Scripts`` (Windows).
    3. ``sysconfig.get_path("scripts")``.
    4. ``shutil.which``.
    5. Next to ``sys.executable`` after symlinks are resolved.

    The path is not passed through ``realpath``. ``ExecStart`` and the
    comparison against an existing unit both use this result, so a unit
    that already points at the virtualenv script is left as it is.
    """
    for candidate in _collector_candidates():
        path = _usable_script(candidate)
        if path:
            return path
    raise ServiceError(
        "Could not find brewvision-collector next to %s. "
        "Install the package in this Python environment and run the command again."
        % sys.executable
    )


def validate_host(host):
    text = str(host or "").strip()
    if not text or _HOST_RE.match(text) is None:
        raise ValueError(
            "host must be a hostname or address without spaces, for example 127.0.0.1"
        )
    return text


def validate_port(port):
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise ValueError("port must be an integer from 1 to 65535")
    if number < 1 or number > 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    return number


def _systemd_quote(value):
    """Quote one ExecStart token. systemd treats ``%`` as a specifier."""
    text = str(value).replace("%", "%%")
    if re.search(r"[\s\"'\\]", text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return '"%s"' % escaped
    return text


def render_unit(executable, mac, host, port, user):
    """Return the unit file text, including a trailing newline."""
    mac = validate_mac(mac)
    host = validate_host(host)
    port = validate_port(port)
    if not _valid_user(user):
        raise ValueError("service user %r is not a safe account name" % (user,))
    path = os.path.abspath(executable)
    if any(char in path for char in ("\n", "\r", "\x00")):
        raise ValueError("collector path cannot contain newlines")
    command = " ".join(
        (
            _systemd_quote(path),
            "--mac",
            _systemd_quote(mac),
            "--host",
            _systemd_quote(host),
            "--port",
            str(port),
        )
    )
    lines = [
        "[Unit]",
        "Description=BrewVision collector",
        "After=bluetooth.target craftbeerpi.service",
        "Wants=bluetooth.target",
        "",
        "[Service]",
        "User=%s" % user,
        "ExecStart=%s" % command,
        "Restart=always",
        "RestartSec=10",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def manual_install_command(mac, host=DEFAULT_HOST, port=DEFAULT_PORT):
    """Command to print when install cannot finish by itself."""
    parts = ["brewvision-collector", "install-service", "--mac", str(mac)]
    if str(host) != DEFAULT_HOST:
        parts.extend(["--host", str(host)])
    if int(port) != DEFAULT_PORT:
        parts.extend(["--port", str(int(port))])
    return " ".join(parts)


def _normalize(text):
    if text is None:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"


def _emit(message, warning, noninteractive):
    if noninteractive:
        if warning:
            logger.warning("%s", message)
        else:
            logger.info("%s", message)
        return
    print(message, flush=True)


def _is_root():
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return False
    try:
        return geteuid() == 0
    except OSError:
        return False


def _prefix(args, noninteractive):
    command = [str(part) for part in args]
    if _is_root():
        return command
    prefixed = ["sudo"]
    if noninteractive:
        prefixed.append("-n")
    prefixed.extend(command)
    return prefixed


def _is_query(args):
    return len(args) >= 2 and args[0] == "systemctl" and args[1] in _QUERY_VERBS


def _exec(cmd, timeout):
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", "not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")


def _run(args, noninteractive, timeout=60):
    """Run a command, adding sudo when this process is not root.

    ``systemctl is-active`` and ``is-enabled`` are tried without sudo. A unit
    that is already correct can be recognized on every CraftBeerPi start
    without a password.
    """
    command = [str(part) for part in args]
    if _is_query(command):
        return _exec(command, timeout)
    return _exec(_prefix(command, noninteractive), timeout)


def _password_required(result):
    if result is None or result.returncode == 0:
        return False
    blob = ((result.stderr or "") + "\n" + (result.stdout or "")).lower()
    if "password is required" in blob or "a password is required" in blob:
        return True
    if "no tty" in blob and "password" in blob:
        return True
    return False


def _sudo_message(mac, host, port):
    return (
        "Could not install the BrewVision collector service because sudo needs a password "
        "or is not allowed to run without one.\n"
        "Run: %s" % manual_install_command(mac, host, port)
    )


def _failure_message(result, mac, host, port):
    if _password_required(result):
        return _sudo_message(mac, host, port)
    detail = (result.stderr or result.stdout or "").strip()
    command = manual_install_command(mac, host, port)
    if detail:
        line = detail.splitlines()[-1].strip()
        return (
            "Could not install the BrewVision collector service: %s\nRun: %s"
            % (line, command)
        )
    return "Could not install the BrewVision collector service.\nRun: %s" % command


def _no_systemd_message(mac, host, port):
    return (
        "systemd is not available, so the BrewVision collector service was not installed.\n"
        "Run: %s" % manual_install_command(mac, host, port)
    )


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return None


def _write_text_root(path, text):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".brewvision-collector-", dir=directory or None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o644)
    except OSError as exc:
        logger.warning("Could not chmod %s: %s", path, exc)


def _checked(args, noninteractive, mac, host, port):
    result = _run(args, noninteractive)
    if result.returncode != 0:
        return _failure_message(result, mac, host, port)
    return None


def _write_unit(text, noninteractive, mac, host, port):
    if _is_root():
        try:
            _write_text_root(UNIT_PATH, text)
        except OSError as exc:
            return "Could not write %s: %s\nRun: %s" % (
                UNIT_PATH,
                exc,
                manual_install_command(mac, host, port),
            )
        return None
    fd, tmp = tempfile.mkstemp(prefix="brewvision-collector-", suffix=".service")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        # mkstemp leaves this file at mode 0600. sudo can read it. A world-writable
        # mode would let another user replace the text before it is copied into /etc.
        error = _checked(["cp", tmp, UNIT_PATH], noninteractive, mac, host, port)
        if error:
            return error
        error = _checked(["chmod", "644", UNIT_PATH], noninteractive, mac, host, port)
        if error:
            return error
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _service_state(noninteractive):
    enabled = _run(["systemctl", "is-enabled", UNIT_NAME], noninteractive)
    active = _run(["systemctl", "is-active", UNIT_NAME], noninteractive)
    is_enabled = enabled.returncode == 0 and (enabled.stdout or "").strip() == "enabled"
    # activating / auto-restart means systemd is already bringing the unit up.
    is_active = (active.stdout or "").strip() in (
        "active",
        "activating",
        "auto-restart",
        "reloading",
    )
    return is_enabled, is_active


def install_service(
    mac,
    host=DEFAULT_HOST,
    port=DEFAULT_PORT,
    user=None,
    executable=None,
    noninteractive=False,
):
    """Write, enable, and start the unit. Rewrite and restart only when it changed.

    ``noninteractive`` uses ``sudo -n`` and logs instead of printing. A missing
    systemd or a sudo password does not raise.
    """
    mac = validate_mac(mac)
    host = validate_host(host)
    port = validate_port(port)
    if user is None:
        user = service_user()
    if executable is None:
        try:
            executable = collector_executable()
        except ServiceError as exc:
            message = "%s\nRun: %s" % (exc, manual_install_command(mac, host, port))
            _emit(message, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", message)
    desired = _normalize(render_unit(executable, mac, host, port, user))
    if not systemd_present():
        message = _no_systemd_message(mac, host, port)
        _emit(message, warning=True, noninteractive=noninteractive)
        return ServiceResult(False, "skipped", message)

    previous = _normalize(_read_text(UNIT_PATH))
    if previous == desired:
        is_enabled, is_active = _service_state(noninteractive)
        if is_enabled and is_active:
            message = "%s is already installed and running." % UNIT_NAME
            _emit(message, warning=False, noninteractive=noninteractive)
            return ServiceResult(True, "unchanged", message)
        error = _checked(
            ["systemctl", "enable", "--now", UNIT_NAME],
            noninteractive,
            mac,
            host,
            port,
        )
        if error:
            _emit(error, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", error)
        message = "%s is installed. Started it." % UNIT_NAME
        _emit(message, warning=False, noninteractive=noninteractive)
        return ServiceResult(True, "started", message)

    error = _write_unit(desired, noninteractive, mac, host, port)
    if error:
        _emit(error, warning=True, noninteractive=noninteractive)
        return ServiceResult(False, "failed", error)
    for args in (
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", UNIT_NAME],
    ):
        error = _checked(args, noninteractive, mac, host, port)
        if error:
            _emit(error, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", error)
    # A unit that was already on disk may still be running the old program.
    # enable --now does not restart a running service. A first install is started
    # by enable --now and is not restarted again.
    action = "installed"
    if previous is not None:
        error = _checked(
            ["systemctl", "restart", UNIT_NAME],
            noninteractive,
            mac,
            host,
            port,
        )
        if error:
            _emit(error, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", error)
        action = "updated"
        lead = "Updated %s and restarted it." % UNIT_NAME
    else:
        lead = "Installed %s and started it." % UNIT_NAME
    message = "%s\nUser=%s\nExecStart=%s\nLogs: journalctl -u %s -f" % (
        lead,
        user,
        desired.split("ExecStart=", 1)[1].splitlines()[0],
        UNIT_NAME,
    )
    _emit(message, warning=False, noninteractive=noninteractive)
    return ServiceResult(True, action, message)


def _unit_missing(result):
    blob = ((result.stderr or "") + "\n" + (result.stdout or "")).lower()
    return (
        "not found" in blob
        or "does not exist" in blob
        or "no such file" in blob
        or "not loaded" in blob
    )


def uninstall_service(noninteractive=False):
    """Disable the unit, remove the file, and reload systemd."""
    if not systemd_present():
        message = "systemd is not available, so there is no collector service to remove."
        _emit(message, warning=False, noninteractive=noninteractive)
        return ServiceResult(True, "skipped", message)
    existing = _read_text(UNIT_PATH)
    disabled = _run(["systemctl", "disable", "--now", UNIT_NAME], noninteractive)
    if disabled.returncode != 0 and not _unit_missing(disabled):
        if _password_required(disabled):
            message = (
                "Could not remove the BrewVision collector service because sudo needs a password.\n"
                "Run: brewvision-collector uninstall-service"
            )
        else:
            detail = (disabled.stderr or disabled.stdout or "systemctl disable failed").strip()
            message = "Could not disable %s: %s" % (UNIT_NAME, detail.splitlines()[-1])
        _emit(message, warning=True, noninteractive=noninteractive)
        return ServiceResult(False, "failed", message)
    if _is_root():
        try:
            os.remove(UNIT_PATH)
        except FileNotFoundError:
            pass
        except OSError as exc:
            message = "Could not remove %s: %s" % (UNIT_PATH, exc)
            _emit(message, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", message)
    else:
        removed = _run(["rm", "-f", UNIT_PATH], noninteractive)
        if removed.returncode != 0:
            if _password_required(removed):
                message = (
                    "Could not remove the BrewVision collector service because sudo needs a password.\n"
                    "Run: brewvision-collector uninstall-service"
                )
            else:
                detail = (removed.stderr or removed.stdout or "rm failed").strip()
                message = "Could not remove %s: %s" % (
                    UNIT_PATH,
                    detail.splitlines()[-1],
                )
            _emit(message, warning=True, noninteractive=noninteractive)
            return ServiceResult(False, "failed", message)
    reloaded = _run(["systemctl", "daemon-reload"], noninteractive)
    if reloaded.returncode != 0 and _password_required(reloaded):
        message = (
            "Removed the unit file but could not reload systemd because sudo needs a password.\n"
            "Run: brewvision-collector uninstall-service"
        )
        _emit(message, warning=True, noninteractive=noninteractive)
        return ServiceResult(False, "failed", message)
    if existing is None:
        message = "%s is not installed." % UNIT_NAME
        action = "absent"
    else:
        message = "Removed %s and disabled it." % UNIT_NAME
        action = "removed"
    _emit(message, warning=False, noninteractive=noninteractive)
    return ServiceResult(True, action, message)


def _parser():
    parser = argparse.ArgumentParser(
        prog="brewvision-collector",
        description="Install or remove the brewvision-collector systemd service.",
    )
    sub = parser.add_subparsers(dest="command")
    install = sub.add_parser(
        "install-service",
        help="Write, enable, and start brewvision-collector.service",
    )
    install.add_argument("mac", nargs="?", help="Thermometer MAC address")
    install.add_argument("host", nargs="?", help="CraftBeerPi listen host (default 127.0.0.1)")
    install.add_argument(
        "port",
        nargs="?",
        type=int,
        help="CraftBeerPi listen port (default 5599)",
    )
    install.add_argument("--mac", dest="mac_flag", help="Thermometer MAC address")
    install.add_argument("--host", dest="host_flag", help="CraftBeerPi listen host")
    install.add_argument("--port", dest="port_flag", type=int, help="CraftBeerPi listen port")
    sub.add_parser(
        "uninstall-service",
        help="Disable and remove brewvision-collector.service",
    )
    return parser


def _normalize_argv(argv):
    argv = [str(item) for item in argv]
    if argv and argv[0] in _COMMANDS:
        return argv
    if "--install-service" in argv and "--uninstall-service" in argv:
        raise ValueError("choose install-service or uninstall-service, not both")
    if "--uninstall-service" in argv:
        rest = [item for item in argv if item != "--uninstall-service"]
        return ["uninstall-service", *rest]
    if "--install-service" in argv:
        rest = [item for item in argv if item != "--install-service"]
        return ["install-service", *rest]
    return argv


def _merged_endpoint(args):
    """Resolve positional and flag MAC, host, and port the same way the collector does."""
    positional = validate_mac(args.mac) if args.mac else None
    flagged = validate_mac(args.mac_flag) if args.mac_flag else None
    if positional and flagged and positional != flagged:
        raise ValueError("--mac and the positional MAC do not match")
    mac = flagged or positional
    if not mac:
        raise ValueError(
            "MAC address is required for install-service (first argument or --mac). "
            "%s is only a placeholder and is not accepted." % PLACEHOLDER_MAC
        )
    host = args.host_flag or args.host or DEFAULT_HOST
    if args.host_flag and args.host and args.host_flag != args.host:
        raise ValueError("--host and the positional host do not match")
    host = validate_host(host)
    if args.port_flag is not None and args.port is not None and args.port_flag != args.port:
        raise ValueError("--port and the positional port do not match")
    if args.port_flag is not None:
        port = args.port_flag
    elif args.port is not None:
        port = args.port
    else:
        port = DEFAULT_PORT
    return mac, host, validate_port(port)


def run_cli(argv):
    """Run install-service or uninstall-service. Return a process exit code."""
    try:
        argv = _normalize_argv(argv)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 2
    if args.command == "uninstall-service":
        result = uninstall_service(noninteractive=False)
        return 0 if result.ok else 1
    if args.command != "install-service":
        parser.print_help(sys.stderr)
        return 2
    try:
        mac, host, port = _merged_endpoint(args)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    try:
        result = install_service(mac, host, port, noninteractive=False)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0 if result.ok else 1
