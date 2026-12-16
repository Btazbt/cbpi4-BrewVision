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
"""One TCP listener per (host, port), shared by the temperature and battery sensors."""
from __future__ import annotations

import asyncio
import json
import logging
import time

logger = logging.getLogger(__name__)

_SERVERS = {}
_REGISTRY_LOCK = None


class HubClosed(Exception):
    """The listener was shut down while a caller was waiting to use it."""


def _registry_lock():
    global _REGISTRY_LOCK
    if _REGISTRY_LOCK is None:
        _REGISTRY_LOCK = asyncio.Lock()
    return _REGISTRY_LOCK


class _Hub:
    """TCP server that fans JSON lines out to sensor callbacks.

    ``ensure`` is serialized with an asyncio lock. A failed bind does not look
    like success to a waiter, and the last unsubscribe closes the socket and
    drops the hub from the registry so a later sensor can bind the port again.
    """

    def __init__(self, host, port):
        self.host = host
        self.port = int(port)
        self.server = None
        self.subs = []
        self.closed = False
        # Monotonic time of the last non-empty line, or None.
        self.last_line_at = None
        self.lines_seen = 0
        self._writers = set()
        self._lock = None
        self._warned_open_bind = False

    def _get_lock(self):
        # Created on the running loop. asyncio.Lock is not reentrant.
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def ensure(self):
        """Start listening. Concurrent callers share one server."""
        async with self._get_lock():
            await self._ensure_locked()

    async def _ensure_locked(self):
        if self.closed:
            raise HubClosed()
        if self.server is not None:
            return
        self.server = await asyncio.start_server(
            self._client, self.host, self.port
        )
        logger.info("BrewVision listening on %s:%s", self.host, self.port)
        self._warn_open_bind()

    def _warn_open_bind(self):
        if self._warned_open_bind:
            return
        host = str(self.host).strip().lower()
        if host not in ("0.0.0.0", "::", "[::]"):
            return
        self._warned_open_bind = True
        logger.warning(
            "BrewVision listening on %s:%s with no authentication. "
            "Anyone who can reach this port can inject temperature and "
            "battery readings. Prefer 127.0.0.1 unless this network is "
            "fully trusted.",
            self.host,
            self.port,
        )

    def subscribe(self, fn):
        """Register a callback without starting the listener."""
        if fn not in self.subs:
            self.subs.append(fn)

    def unsubscribe(self, fn):
        """Drop a callback. Does not close the listener; ``release`` does."""
        if fn in self.subs:
            self.subs.remove(fn)

    async def activate(self, fn):
        """Subscribe ``fn`` and ensure the listener is up. Holds the hub lock."""
        async with self._get_lock():
            if self.closed:
                raise HubClosed()
            if fn not in self.subs:
                self.subs.append(fn)
            try:
                await self._ensure_locked()
            except Exception:
                if fn in self.subs:
                    self.subs.remove(fn)
                raise

    async def release(self, fn):
        """Unsubscribe ``fn``. Close and evict the hub when nobody remains."""
        async with self._get_lock():
            if fn in self.subs:
                self.subs.remove(fn)
            if self.subs or self.closed:
                return
            self.closed = True
            await self._close_locked()
            self._evict()

    async def close(self):
        """Shut the listener down regardless of subscribers."""
        async with self._get_lock():
            self.closed = True
            self.subs = []
            await self._close_locked()
            self._evict()

    def _evict(self):
        key = (self.host, int(self.port))
        if _SERVERS.get(key) is self:
            del _SERVERS[key]

    async def _close_locked(self):
        server = self.server
        self.server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                logger.debug("BrewVision server close failed", exc_info=True)
        # Let handlers that were already accepted register their writers, then close them.
        await asyncio.sleep(0)
        for writer in list(self._writers):
            try:
                writer.close()
            except Exception:
                pass
        self._writers.clear()

    async def _client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        logger.info("BrewVision collector connected %s", peer)
        self._writers.add(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                self.lines_seen += 1
                # Any non-empty line counts as data, even if it is not JSON.
                if line.strip():
                    self.last_line_at = time.monotonic()
                try:
                    msg = json.loads(line.decode().strip())
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                for fn in list(self.subs):
                    try:
                        result = fn(msg)
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception as exc:
                        logger.warning("BrewVision subscriber: %s", exc)
        except Exception as exc:
            logger.info("BrewVision collector closed: %s", exc)
        finally:
            self._writers.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("BrewVision collector disconnected")


def _hub(host, port) -> _Hub:
    """Return the shared listener for this address, creating it if needed."""
    host = str(host).strip() or "127.0.0.1"
    return _get_hub(host, int(port))


def _get_hub(host, port) -> _Hub:
    key = (str(host), int(port))
    hub = _SERVERS.get(key)
    if hub is None or hub.closed:
        hub = _Hub(key[0], key[1])
        _SERVERS[key] = hub
    return hub


async def acquire(host, port, fn) -> _Hub:
    """Subscribe ``fn`` to the shared listener, creating it if needed."""
    host = str(host).strip() or "127.0.0.1"
    port = int(port)
    while True:
        async with _registry_lock():
            hub = _get_hub(host, port)
        try:
            await hub.activate(fn)
            return hub
        except HubClosed:
            continue


async def shutdown_all_hubs():
    """Test helper: close every listener and empty the registry."""
    global _REGISTRY_LOCK
    hubs = list(_SERVERS.values())
    _SERVERS.clear()
    # The registry lock is bound to the loop that first awaited it.
    _REGISTRY_LOCK = None
    for hub in hubs:
        try:
            await hub.close()
        except Exception:
            logger.debug("BrewVision hub shutdown failed", exc_info=True)
