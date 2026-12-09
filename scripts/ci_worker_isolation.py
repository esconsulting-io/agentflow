"""Give each pytest-xdist worker its own Redis server in consolidated CI test jobs.

Loaded with ``-p scripts.ci_worker_isolation``. pytest-xdist sets ``PYTEST_XDIST_WORKER`` (``gw0``, ``gw1``, ...)
before a worker parses its configuration, so this module runs before ``tests/conftest.py`` and before any test
module reads a Redis URL. With ``CI_REDIS_WORKER_PORT_BASE`` set, worker ``gwN`` points every Redis URL the
suite reads at ``port_base + N`` and keeps the database number, so workers never share keys. PostgreSQL needs
nothing here: every test process provisions its own uniquely named session database
(``tests/fixtures/session_database.py``).

Without ``CI_REDIS_WORKER_PORT_BASE``, or outside an xdist worker, the module changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import os
import re
from urllib.parse import urlsplit, urlunsplit

REDIS_URL_VARIABLES = ("REDIS_URL", "BUDGET_TEST_REDIS_URL", "PROVIDER_ACCOUNTING_TEST_REDIS_URL")
_WORKER_ID = re.compile(r"^gw(\d+)$")


def worker_redis_port(environment: Mapping[str, str]) -> int | None:
    """The Redis port this xdist worker owns, or ``None`` when worker isolation is off."""

    base = environment.get("CI_REDIS_WORKER_PORT_BASE", "").strip()
    match = _WORKER_ID.match(environment.get("PYTEST_XDIST_WORKER", ""))
    if not base or match is None:
        return None
    return int(base) + int(match.group(1))


def with_port(url: str, port: int) -> str:
    """``url`` aimed at ``port`` on the same host, keeping scheme, credentials and database number."""

    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    credentials = parts.netloc.rpartition("@")[0]
    netloc = f"{credentials}@{host}:{port}" if credentials else f"{host}:{port}"
    return urlunsplit(parts._replace(netloc=netloc))


def isolate_worker_redis(environment: MutableMapping[str, str]) -> None:
    port = worker_redis_port(environment)
    if port is None:
        return
    for variable in REDIS_URL_VARIABLES:
        url = environment.get(variable)
        if url:
            environment[variable] = with_port(url, port)


isolate_worker_redis(os.environ)
