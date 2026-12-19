"""Network boundary for the tests that use PostgreSQL and Redis.

A test in these suites may reach loopback and the hosts that its database and Redis URLs name. Every other connection
or DNS lookup is refused and fails the test, also when product code catches the error: a background task that calls a
real provider would otherwise pass online, pass offline, and change what a later test sees.

The guard replaces the connect and lookup functions of Python's ``socket`` module, which every client used here goes
through. It does not see sockets that a C library opens itself, such as libpq's, and does not reach child processes.

The unit and component tiers refuse connections through pytest-socket (``tests/fixtures/hermetic.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import functools
import ipaddress
import os
from pathlib import Path
import socket
import threading
import traceback
from typing import Any
from urllib.parse import urlsplit

import pytest
import pytest_socket

from scripts.ci_worker_isolation import REDIS_URL_VARIABLES

_ROOT = Path(__file__).resolve().parents[2]
_SUITES = tuple(_ROOT / "tests" / name for name in ("api", "integration", "security"))
# Tests that exist to call something real. Hosted CI does not select them.
_LIVE_MARKERS = ("real_api", "live", "performance")


class NetworkBlockedError(RuntimeError):
    """A test tried to reach a host outside the test environment. Not an OSError: clients retry those."""


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return None


def _service_hosts() -> Iterator[str]:
    """The hosts of the configured services, by name and by address."""
    for variable in ("DATABASE_URL", *REDIS_URL_VARIABLES):
        host = urlsplit(os.environ.get(variable, "")).hostname
        if host:
            yield host
            if _address(host) is None:
                yield from (str(entry[4][0]) for entry in socket.getaddrinfo(host, None))


def _call_site() -> str:
    """The calls in this repository that led to the attempt, innermost last."""
    frames = [
        f"{Path(frame.filename).relative_to(_ROOT)}:{frame.lineno} {frame.name}"
        for frame in traceback.extract_stack()
        if frame.filename.startswith(f"{_ROOT}/") and "/.venv/" not in frame.filename and frame.filename != __file__
    ]
    return "\n".join(f"    {frame}" for frame in frames[-8:]) or f"    thread {threading.current_thread().name}"


class NetworkGuard:
    """Refuses and records network access while a guarded test runs, and fails that test at its teardown."""

    def __init__(self, suites: tuple[Path, ...] = _SUITES) -> None:
        self._suites = suites
        self._allowed = {"", "localhost", *_service_hosts()}
        self._attempts: list[str] = []
        self._active = False
        self._guard_connections()
        self._guard_lookups()

    def _guard_connections(self) -> None:
        for name in ("connect", "connect_ex", "sendto"):
            setattr(socket.socket, name, self._guarded_method(getattr(socket.socket, name)))
        # After every test pytest-socket restores the ``connect`` it saved at import, before fixtures are torn down.
        pytest_socket._true_connect = socket.socket.connect

    def _guarded_method(self, original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def guarded(connection: socket.socket, *args: Any) -> Any:
            if self._active and isinstance(args[-1], tuple):  # a Unix socket has a path instead
                self._check(args[-1][0])
            return original(connection, *args)

        return guarded

    def _guard_lookups(self) -> None:
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
            setattr(socket, name, self._guarded_lookup(getattr(socket, name)))

        # asyncio looks names up in a thread, where the code that asked is no longer on the stack.
        original = asyncio.base_events.BaseEventLoop.getaddrinfo
        guard = self

        async def getaddrinfo(self, host, port, **options):
            guard._check_lookup(host)
            return await original(self, host, port, **options)

        asyncio.base_events.BaseEventLoop.getaddrinfo = getaddrinfo

    def _guarded_lookup(self, original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def guarded(host: str | bytes | None, *args: Any, **options: Any) -> Any:
            self._check_lookup(host)
            return original(host, *args, **options)

        return guarded

    def _check_lookup(self, host: str | bytes | None) -> None:
        if not self._active:
            return
        name = host.decode() if isinstance(host, bytes) else host or ""
        if _address(name) is None:  # an address needs no lookup
            self._check(name)

    def _check(self, host: str) -> None:
        address = _address(host)
        if host in self._allowed or (address is not None and (address.is_loopback or address.is_unspecified)):
            return
        self._attempts.append(f"{host}, from\n{_call_site()}")
        raise NetworkBlockedError(f"Tests may not reach {host}; only loopback and the configured services are allowed")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        self._active = any(item.path.is_relative_to(suite) for suite in self._suites) and not any(
            item.get_closest_marker(name) for name in _LIVE_MARKERS
        )

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self) -> Iterator[None]:
        """After the fixtures are gone, so that what they drain or cancel still counts."""
        try:
            result = yield
        except (Exception, pytest.fail.Exception) as error:
            if report := self._take_report():
                error.add_note(report)
            raise
        if report := self._take_report():
            pytest.fail(report, pytrace=False)
        return result

    def _take_report(self) -> str:
        attempts, self._attempts = self._attempts, []
        if not attempts:
            return ""
        return (
            "This test tried to reach the network, perhaps from a background task. Replace the remote side with a "
            "fake (see tests/fixtures/provider_model_listing.py and fake_llm.py).\n"
            + "\n".join(dict.fromkeys(attempts))
        )
