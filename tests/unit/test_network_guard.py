"""The network boundary of the database suites (``tests/fixtures/network_guard.py``)."""

from __future__ import annotations

import os
from pathlib import Path
import re

from tests.fixtures.fast_child import run_fast_child

_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST = """
from pathlib import Path
from tests.fixtures.network_guard import NetworkGuard

def pytest_configure(config):
    config.pluginmanager.register(NetworkGuard((Path(__file__).parent,)))
"""
_SUITE = """
import asyncio
import contextlib
import socket
import threading

import httpx
import pytest


async def _background(url):
    with contextlib.suppress(Exception):
        async with httpx.AsyncClient() as client:
            await client.get(url)


async def test_swallowed_lookup_in_a_task():
    await asyncio.create_task(_background("https://provider.example.test/models"))


async def test_swallowed_connection_in_a_task():
    await asyncio.create_task(_background("http://192.0.2.1/models"))


def test_swallowed_connection_in_a_thread():
    def call():
        with contextlib.suppress(Exception):
            socket.create_connection(("192.0.2.2", 80), timeout=1)

    thread = threading.Thread(target=call)
    thread.start()
    thread.join()


@pytest.fixture
def late_call():
    yield
    with contextlib.suppress(Exception):
        socket.create_connection(("192.0.2.3", 80), timeout=1)


def test_call_while_fixtures_are_torn_down(late_call):
    pass


async def test_loopback_and_configured_services():
    server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    for host in ("127.0.0.1", "localhost"):
        _, writer = await asyncio.open_connection(host, port)
        writer.close()
    server.close()
    with pytest.raises(OSError):  # allowed, but this test environment has no such service
        socket.create_connection(("192.0.2.9", 6379), timeout=0.01)
    ours, theirs = socket.socketpair()
    ours.close()
    theirs.close()


@pytest.mark.real_api
def test_live_test_may_look_up_a_host():
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("provider.invalid", 443)
"""


def test_a_network_attempt_fails_its_test_even_when_the_error_is_swallowed(tmp_path):
    """Fails when an attempt to reach another host from a task, a thread or a fixture teardown goes unreported, or
    when a test cannot reach loopback or a configured service."""
    (tmp_path / "conftest.py").write_text(_CONFTEST)
    (tmp_path / "test_suite.py").write_text(_SUITE)
    (tmp_path / "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\nmarkers = real_api: live\n")
    environment = {**os.environ, "PYTHONPATH": str(_ROOT), "REDIS_URL": "redis://192.0.2.9:6379/0"}
    environment.pop("DATABASE_URL", None)

    result = run_fast_child(
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-rA",
        str(tmp_path),
        warm=False,
        cwd=tmp_path,
        env=environment,
        timeout=60,
    )

    outcomes = re.findall(r"^(ERROR|FAILED) \S+::(\w+)", result.stdout, re.MULTILINE)
    assert outcomes == [
        ("ERROR", "test_swallowed_lookup_in_a_task"),
        ("ERROR", "test_swallowed_connection_in_a_task"),
        ("ERROR", "test_swallowed_connection_in_a_thread"),
        ("ERROR", "test_call_while_fixtures_are_torn_down"),
    ], result.stdout + result.stderr
    for host in ("provider.example.test", "192.0.2.1", "192.0.2.2", "192.0.2.3"):
        assert f"\n{host}, from\n" in result.stdout
