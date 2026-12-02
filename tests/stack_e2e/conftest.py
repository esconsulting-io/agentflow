"""Black-box HTTP fixtures for the per-PR stack E2E suite.

The suite talks only HTTP to a stack started by ``scripts/stack_e2e.sh up``
(core API with WORKER_MODE=web, worker with WORKER_MODE=worker, PostgreSQL,
Redis and the scripted provider). It never imports the application. Run it
with ``scripts/stack_e2e.sh test`` or, against a stack that is already up::

    set -a; source tests/stack_e2e/.stack/env; set +a
    uv run pytest tests/stack_e2e -m stack --confcutdir=tests/stack_e2e

A missing stack is a failure, not a skip.
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from urllib.parse import urlsplit

import httpx
import pytest


def _local_url(name: str) -> str:
    url = os.environ[name].rstrip("/")
    assert urlsplit(url).hostname in {"127.0.0.1", "localhost"}, f"{name} must be the disposable local stack"
    return url


@pytest.fixture(scope="session")
def core_url() -> str:
    return _local_url("E2E_CORE_URL")


@pytest.fixture(scope="session")
def worker_url() -> str:
    return _local_url("E2E_WORKER_URL")


@pytest.fixture(scope="session")
def provider() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=_local_url("E2E_PROVIDER_URL"), timeout=10) as client:
        yield client


@pytest.fixture(scope="session")
def api(core_url: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=f"{core_url}/api/v1", timeout=120) as client:
        yield client


@pytest.fixture
def conversations(api: httpx.Client) -> Iterator[list[str]]:
    """Conversation ids a test created; deleted afterwards."""
    created: list[str] = []
    yield created
    for conversation_id in created:
        api.delete(f"/conversations/{conversation_id}")
