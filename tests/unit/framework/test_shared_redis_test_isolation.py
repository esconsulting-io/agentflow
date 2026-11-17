"""Regression: per-test reset of the shared Redis client + dedup state.

The shared ``redis.asyncio`` client (``framework.utils.redis_pool``) binds
its connection pool to the event loop that first uses it. pytest-asyncio
runs every async test on a fresh loop, so a client cached during one test
raises ``Event loop is closed`` for every operation in the next. That
silently neuters the request-dedup compare-and-delete in
``RequestLockLease.release``: a successfully-acquired ``agentflow_request_lock:*``
key is never freed, so the next same-key request 409s for the full 30s
TTL. Concretely it made
``tests/unit/app/endpoints/test_chat_regenerate_validation.py`` flake under
CI (``REDIS_URL`` set) with a varying subset failing run-to-run.

The fix is an autouse reset in ``tests/conftest.py`` that drops the cached
client and the in-process dedup fallback before/after every test, so the
client is rebuilt on the current test's loop and dedup is order- and
loop-independent. This single-test design exercises both halves of the
contract in one function so the regression coverage doesn't depend on
outer test ordering (e.g. ``pytest-randomly``):

1. Pre-assert the autouse fixture left the module-global caches clean
   before this test ran. If the fixture is unwired or stops invoking
   ``reset_shared_redis`` / ``_reset_for_testing``, this catches it.
2. Dirty the same caches the autouse fixture exists to reset.
3. Call the reset functions directly — the same calls the autouse fixture
   makes — and assert the state is wiped. If either function regresses,
   this catches it.
"""

from __future__ import annotations

import pytest

from framework.execution import request_lock
from framework.utils import redis_pool

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.regression]

_SENTINEL_KEY = "agentflow_request_lock:isolation-probe:conv:msg"


def test_autouse_fixture_resets_shared_redis_and_dedup_state() -> None:
    # The autouse fixture must have already cleaned these caches before this
    # test runs — if it didn't wire up or stopped calling the reset helpers,
    # this assertion catches it.
    assert redis_pool._redis_checked is False
    assert redis_pool._redis_client is None
    assert _SENTINEL_KEY not in request_lock._local_locks

    # Dirty the module-global caches the autouse fixture exists to reset.
    redis_pool._redis_checked = True
    redis_pool._redis_client = object()  # stand-in for a loop-bound client
    assert request_lock._local_acquire(_SENTINEL_KEY, 30) is not None
    assert _SENTINEL_KEY in request_lock._local_locks

    # Invoke the same reset code the autouse fixture calls. If either
    # helper regresses, the post-assertions below catch it.
    redis_pool.reset_shared_redis()
    request_lock._reset_for_testing()

    assert redis_pool._redis_checked is False
    assert redis_pool._redis_client is None
    assert _SENTINEL_KEY not in request_lock._local_locks
    assert request_lock._local_acquire(_SENTINEL_KEY, 30) is not None
