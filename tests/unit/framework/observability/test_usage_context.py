"""Unit tests for the request-scoped usage-context ContextVars.

These ContextVars carry principal attribution from request-time auth
resolution to the LLM usage writer (landing in PR 3). The invariants
under test:

- Defaults are the "uncontextualized background task" state
  (``None`` / ``"system"``).
- ``.set()`` returns a token that ``.reset()`` consumes, so values don't
  leak between sequential request scopes.
- Sibling asyncio tasks each see their own copy, so two concurrent
  requests can't cross-attribute a write.
"""

from __future__ import annotations

import asyncio

import pytest

from framework.observability.usage_context import (
    request_principal_type,
    request_user_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_defaults_are_system_with_no_user() -> None:
    """Default state must match the documented contract — background task."""
    assert request_user_id.get() is None
    assert request_principal_type.get() == "system"


def test_set_and_reset_restore_defaults() -> None:
    """``reset()`` must return both vars to their default values.

    A request that sets the vars and then scopes out (Starlette task
    teardown) should leave the next-request cold state clean.
    """
    user_token = request_user_id.set("auth0|user-1")
    principal_token = request_principal_type.set("human")

    assert request_user_id.get() == "auth0|user-1"
    assert request_principal_type.get() == "human"

    request_principal_type.reset(principal_token)
    request_user_id.reset(user_token)

    assert request_user_id.get() is None
    assert request_principal_type.get() == "system"


@pytest.mark.asyncio
async def test_isolation_between_concurrent_requests() -> None:
    """Two concurrent asyncio tasks must see independent ContextVar state.

    ``asyncio.create_task`` copies contextvars per task at creation time,
    so a ``.set()`` in task A cannot be observed by task B even though
    they run under the same event loop. This is the invariant the writer
    relies on — two simultaneous requests must not cross-attribute.
    """
    observed: dict[str, tuple[str | None, str]] = {}

    async def simulate_request(
        name: str,
        user_id: str | None,
        principal: str,
        start: asyncio.Event,
        finish: asyncio.Event,
    ) -> None:
        if user_id is not None:
            request_user_id.set(user_id)
        request_principal_type.set(principal)  # type: ignore[arg-type]

        # Signal we've set and await the sibling before reading back;
        # forces interleaving so a broken ContextVar would leak values.
        start.set()
        await finish.wait()

        observed[name] = (request_user_id.get(), request_principal_type.get())

    start_a = asyncio.Event()
    start_b = asyncio.Event()
    finish = asyncio.Event()

    task_a = asyncio.create_task(simulate_request("a", "auth0|user-A", "human", start_a, finish))
    task_b = asyncio.create_task(simulate_request("b", None, "service", start_b, finish))

    await start_a.wait()
    await start_b.wait()
    finish.set()

    await asyncio.gather(task_a, task_b)

    assert observed["a"] == ("auth0|user-A", "human")
    assert observed["b"] == (None, "service")
    # And the parent task still sees defaults — the sets inside the child
    # tasks did not leak outward.
    assert request_user_id.get() is None
    assert request_principal_type.get() == "system"


@pytest.mark.asyncio
async def test_child_task_inherits_parent_snapshot_but_edits_are_local() -> None:
    """A child task sees the parent's ContextVar snapshot at task-creation time.

    This is the inverse isolation property of the concurrent-requests test:
    a child inherits the parent's values (which is how ``fire_and_forget``
    under a request sees the user_id the middleware set), but edits in the
    child don't leak back up.
    """
    user_token = request_user_id.set("auth0|parent")
    principal_token = request_principal_type.set("human")

    async def child() -> tuple[str | None, str]:
        inherited = (request_user_id.get(), request_principal_type.get())
        # Override in the child — must NOT leak back to the parent.
        request_user_id.set("auth0|child-override")
        request_principal_type.set("service")
        return inherited

    try:
        inherited = await asyncio.create_task(child())
        assert inherited == ("auth0|parent", "human")
        # Parent view unchanged by the child's edits.
        assert request_user_id.get() == "auth0|parent"
        assert request_principal_type.get() == "human"
    finally:
        request_principal_type.reset(principal_token)
        request_user_id.reset(user_token)
