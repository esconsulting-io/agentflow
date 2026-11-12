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

from app.endpoints import execution

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _kwargs(**overrides):
    base = {
        "requested_conversation_id": None,
        "current_user": SimpleNamespace(user_id="user_1", tenant_name="acme"),
        "owner_user_id": "user_1",
        "agent": SimpleNamespace(name="MainAgent"),
        "agent_db_id": "agent_1",
        "request": SimpleNamespace(title="New Conversation", conversation_access=None),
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


@pytest.mark.asyncio
async def test_origin_keyed_request_returns_the_staged_sync_flag(monkeypatch):
    """The origin path is the only one that can leave a sync pending; losing
    that flag silently skips the origin sync for every origin-keyed turn."""
    resolved = SimpleNamespace(was_created=True, conversation=SimpleNamespace(id="conv_1"))
    calls: dict[str, dict] = {}

    async def fake_origin_resolve(**kwargs):
        calls["origin"] = kwargs
        return resolved

    monkeypatch.setattr(execution, "_resolve_origin_conversation_before_sync", fake_origin_resolve)
    monkeypatch.setattr(execution, "_tool_preflight_before_conversation_create", lambda **_kw: None)
    monkeypatch.setattr(execution, "_stage_existing_origin_sync", lambda _result, **_kw: True)

    result, origin_sync_pending = await execution._resolve_chat_conversation(**_kwargs(origin_id="origin_42"))

    assert result is resolved
    assert origin_sync_pending is True
    assert calls["origin"]["origin_id"] == "origin_42"


@pytest.mark.asyncio
async def test_origin_path_propagates_a_not_pending_sync(monkeypatch):
    """A hardcoded ``True`` would be as wrong as a hardcoded ``False``."""
    resolved = SimpleNamespace(was_created=False, conversation=SimpleNamespace(id="conv_1"))

    async def fake_origin_resolve(**_kwargs):
        return resolved

    monkeypatch.setattr(execution, "_resolve_origin_conversation_before_sync", fake_origin_resolve)
    monkeypatch.setattr(execution, "_tool_preflight_before_conversation_create", lambda **_kw: None)
    monkeypatch.setattr(execution, "_stage_existing_origin_sync", lambda _result, **_kw: False)

    _result, origin_sync_pending = await execution._resolve_chat_conversation(**_kwargs(origin_id="origin_42"))

    assert origin_sync_pending is False


@pytest.mark.asyncio
async def test_continuation_takes_the_ordinary_resolve_path(monkeypatch):
    """A request carrying a conversation id must never take the origin branch,
    even when an origin id is also present."""
    resolved = SimpleNamespace(was_created=False, conversation=SimpleNamespace(id="conv_existing"))
    took_origin_path = False

    async def fake_origin_resolve(**_kwargs):
        nonlocal took_origin_path
        took_origin_path = True
        return resolved

    async def fake_resolve_or_create(**kwargs):
        assert kwargs["requested_conversation_id"] == "conv_existing"
        return resolved

    monkeypatch.setattr(execution, "_resolve_origin_conversation_before_sync", fake_origin_resolve)
    monkeypatch.setattr(execution, "_resolve_or_create_conversation", fake_resolve_or_create)
    # Patched so that taking the origin branch fails on the assertion below
    # rather than incidentally, on a collaborator this test does not stub.
    monkeypatch.setattr(execution, "_tool_preflight_before_conversation_create", lambda **_kw: None)
    monkeypatch.setattr(execution, "_stage_existing_origin_sync", lambda _result, **_kw: True)

    result, origin_sync_pending = await execution._resolve_chat_conversation(
        **_kwargs(requested_conversation_id="conv_existing", origin_id="origin_42")
    )

    assert result is resolved
    assert origin_sync_pending is False
    assert took_origin_path is False


@pytest.mark.asyncio
async def test_fresh_non_origin_request_resolves_without_a_pending_sync(monkeypatch):
    resolved = SimpleNamespace(was_created=True, conversation=SimpleNamespace(id="conv_new"))

    async def fake_resolve_or_create(**kwargs):
        assert kwargs["requested_conversation_id"] is None
        return resolved

    monkeypatch.setattr(execution, "_resolve_or_create_conversation", fake_resolve_or_create)

    result, origin_sync_pending = await execution._resolve_chat_conversation(**_kwargs())

    assert result is resolved
    assert origin_sync_pending is False


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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

    from app.endpoints import internal_evals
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
