"""The chat endpoint's conversation-resolution branch.

Origin-keyed creation and ordinary resolve-or-create take different paths, and
only the origin path can leave an origin sync pending. Breaking that — returning
``False`` unconditionally — passed the entire 11,608-test suite before these
tests existed, so the branch was refactored with no protection at all.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app import agent_start_service as execution


def _kwargs(**overrides):
    base = {
        "requested_conversation_id": None,
        "current_user": SimpleNamespace(user_id="user_1", tenant_name="acme"),
        "owner_user_id": "user_1",
        "agent": SimpleNamespace(name="MainAgent"),
        "agent_db_id": "agent_1",
        "request": SimpleNamespace(
            title="New Conversation",
            conversation_access=None,
            selected_tools=None,
            tool_choice=None,
            tool_approval_policies=None,
        ),
        "conv_metadata": {},
        "origin_type": "user_chat",
        "origin_id": None,
        "origin_metadata": {},
        "access_grants": [],
        "context_refs": [],
        "allow_root_agent_switch": False,
        "tool_preflight": SimpleNamespace(),
    }
    base.update(overrides)
    return base


def _origin_conversation(conversation_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=conversation_id, agent_id="agent_1", origin_type="user_chat", metadata={})


def _fake_origin_lookup(monkeypatch, *, existing, created=None):
    """Fake the ConversationService origin lookups the real origin path calls."""
    find = AsyncMock(return_value=existing)
    get_or_create = AsyncMock(return_value=(created, True))
    monkeypatch.setattr(execution.ConversationService, "find_conversation_by_origin", find)
    monkeypatch.setattr(execution.ConversationService, "get_or_create_conversation_by_origin", get_or_create)
    monkeypatch.setattr(execution, "require_conversation_access", AsyncMock())
    return find, get_or_create


async def test_origin_keyed_request_returns_the_staged_sync_flag(monkeypatch):
    """The origin path is the only one that can leave a sync pending; losing
    that flag silently skips the origin sync for every origin-keyed turn."""
    existing = _origin_conversation("conv_1")
    find, get_or_create = _fake_origin_lookup(monkeypatch, existing=existing)
    tool_preflight = SimpleNamespace(prepared_active_goal=object(), approval_policy_context=object())

    result, origin_sync_pending = await execution._resolve_chat_conversation(
        **_kwargs(origin_id="origin_42", tool_preflight=tool_preflight)
    )

    assert result.conversation is existing
    assert result.was_created is False
    assert origin_sync_pending is True
    assert find.await_args.kwargs["origin_id"] == "origin_42"
    get_or_create.assert_not_awaited()
    # Staging the sync discards preflight state so it is reloaded after serialization.
    assert tool_preflight.prepared_active_goal is None
    assert tool_preflight.approval_policy_context is None


async def test_origin_path_propagates_a_not_pending_sync(monkeypatch):
    """A hardcoded ``True`` would be as wrong as a hardcoded ``False``."""
    created = _origin_conversation("conv_1")
    _find, get_or_create = _fake_origin_lookup(monkeypatch, existing=None, created=created)

    result, origin_sync_pending = await execution._resolve_chat_conversation(**_kwargs(origin_id="origin_42"))

    assert result.conversation is created
    assert result.was_created is True
    assert origin_sync_pending is False
    assert get_or_create.await_args.kwargs["origin_id"] == "origin_42"


async def test_continuation_takes_the_ordinary_resolve_path(monkeypatch):
    """A request carrying a conversation id must never take the origin branch,
    even when an origin id is also present."""
    resolved = SimpleNamespace(was_created=False, conversation=SimpleNamespace(id="conv_existing"))
    find, get_or_create = _fake_origin_lookup(monkeypatch, existing=_origin_conversation("conv_origin"))

    async def fake_resolve_or_create(**kwargs):
        assert kwargs["requested_conversation_id"] == "conv_existing"
        return resolved

    monkeypatch.setattr(execution, "resolve_or_create_conversation", fake_resolve_or_create)

    result, origin_sync_pending = await execution._resolve_chat_conversation(
        **_kwargs(requested_conversation_id="conv_existing", origin_id="origin_42")
    )

    assert result is resolved
    assert origin_sync_pending is False
    find.assert_not_awaited()
    get_or_create.assert_not_awaited()


async def test_fresh_non_origin_request_resolves_without_a_pending_sync(monkeypatch):
    resolved = SimpleNamespace(was_created=True, conversation=SimpleNamespace(id="conv_new"))

    async def fake_resolve_or_create(**kwargs):
        assert kwargs["requested_conversation_id"] is None
        return resolved

    monkeypatch.setattr(execution, "resolve_or_create_conversation", fake_resolve_or_create)

    result, origin_sync_pending = await execution._resolve_chat_conversation(**_kwargs())

    assert result is resolved
    assert origin_sync_pending is False


async def test_internal_eval_continues_its_own_conversation(monkeypatch):
    """A later eval turn must reuse its conversation without opening public chat writes."""
    conversation = SimpleNamespace(
        id="conv_eval",
        agent_id="agent_1",
        origin_type="experiment",
        origin_id="eval_current",
        access_level="editor",
    )
    monkeypatch.setattr(execution.ConversationService, "get_conversation", AsyncMock(return_value=conversation))

    result, pending = await execution._resolve_chat_conversation(
        **_kwargs(
            requested_conversation_id="conv_eval",
            origin_type="experiment",
            origin_id="eval_current",
            experiment_id="eval_current",
            request=SimpleNamespace(title=None, conversation_access=None),
        )
    )

    assert result.conversation is conversation
    assert result.was_created is False
    assert pending is False


@pytest.mark.parametrize(
    ("conversation", "expected"),
    [
        (None, "new"),
        (SimpleNamespace(origin_type="experiment", origin_id="eval_first_turn"), "eval_first_turn"),
        (SimpleNamespace(origin_type="user_chat", origin_id=None), 404),
    ],
    ids=["first-turn", "follow-up", "user-conversation"],
)
async def test_internal_eval_follow_up_turn_keeps_its_conversation_experiment(monkeypatch, conversation, expected):
    """A runner's later turn names its conversation; it continues that experiment and nothing else."""
    from fastapi import HTTPException

    from agentflow_core.app.endpoints import internal_evals
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    principal = authenticated_principal_fixture(user_id=canonical_test_user_id("eval-runner"), tenant_name="tenant-a")
    lookup = AsyncMock(return_value=conversation)
    monkeypatch.setattr(internal_evals.ConversationService, "get_conversation", lookup)
    conversation_id = None if expected == "new" else "conv_eval"
    if expected == 404:
        with pytest.raises(HTTPException) as exc_info:
            await internal_evals._internal_experiment_id(conversation_id, principal)
        assert exc_info.value.status_code == 404
        return
    experiment_id = await internal_evals._internal_experiment_id(conversation_id, principal)
    if expected == "new":
        assert experiment_id
        lookup.assert_not_awaited()
    else:
        assert experiment_id == expected
        lookup.assert_awaited_once_with("conv_eval", user_id=principal.user_id)
