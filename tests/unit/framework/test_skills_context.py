"""Tests for the scoped_skill_names contextvar plumbing.

Covers (a) basic set/get round-trip, (b) clear_context() wipes the scope,
and (c) per-task isolation under asyncio.gather so concurrent journey/chat
calls cannot leak each other's narrowing.
"""

from __future__ import annotations

import asyncio

import pytest

from framework.context.tool_context import (
    clear_context,
    ensure_request_cache,
    get_skills,
    set_skills,
)

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


@pytest.fixture(autouse=True)
def _isolate_context():
    clear_context()
    yield
    clear_context()


class TestSetGet:
    def test_unset_returns_none(self):
        ensure_request_cache()
        assert get_skills() is None

    def test_round_trip(self):
        set_skills(["alpha", "beta"])
        assert get_skills() == ["alpha", "beta"]

    def test_returns_a_copy(self):
        set_skills(["alpha"])
        names = get_skills()
        assert names is not None
        names.append("beta")
        # Mutating the returned list must not pollute the stored scope.
        assert get_skills() == ["alpha"]

    def test_clear_context_wipes_scope(self):
        set_skills(["alpha"])
        clear_context()
        assert get_skills() is None


class TestConcurrencyIsolation:
    @pytest.mark.asyncio
    async def test_concurrent_tasks_see_their_own_scope(self):
        """Two parallel agent invocations with different skill scopes must
        each render their own narrowed catalog without crosstalk.

        contextvars copy on task creation; setting inside the task must not
        leak back to the parent or to a sibling task. This is the load-bearing
        guarantee for the per-call override pattern.
        """

        async def _set_and_observe(scope: list[str], settle_ms: int) -> list[str] | None:
            set_skills(scope)
            # Yield control so the sibling task interleaves between set and read.
            await asyncio.sleep(settle_ms / 1000.0)
            return get_skills()

        results = await asyncio.gather(
            asyncio.create_task(_set_and_observe(["task-a-skill"], settle_ms=10)),
            asyncio.create_task(_set_and_observe(["task-b-1", "task-b-2"], settle_ms=5)),
        )
        assert results[0] == ["task-a-skill"]
        assert results[1] == ["task-b-1", "task-b-2"]
        # Parent context never had a scope set, so it's still None.
        assert get_skills() is None
