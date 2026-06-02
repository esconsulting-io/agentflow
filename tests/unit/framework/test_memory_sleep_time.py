import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.memory import sleep_time
from framework.memory.memory_service import MemoryUpdate
from framework.memory.sleep_time import (
    _CREATION_PROMPT_WITH_AGENT,
    _MAX_TRACKED_CONVERSATIONS,
    _MEMORY_UPDATE_SCHEMA_WITH_AGENT,
    _format_parts,
    _last_creation_count,
    _lru_touch,
    _resolve_agent_label,
    _schedule_counter,
    _scope_tag,
    _suppressed_conversations,
    schedule_memory_creation,
)

pytestmark = [pytest.mark.unit]


def _part(part_type: str, content: str | None = None):
    return SimpleNamespace(part_type=part_type, content=content)


def test_format_parts_filters_and_windows():
    parts = [
        _part("user", "Hello"),
        _part("tool_request", '{"name": "search"}'),
        _part("tool_response", '{"results": []}'),
        _part("sub_agent_request", "delegate"),
        _part("system_event", "summary"),
        _part("agent_text", "Here you go"),
        _part("user", None),
    ]
    result = _format_parts(parts)
    assert "user: Hello" in result
    assert "agent: Here you go" in result
    assert "tool_request" not in result
    assert "system_event" not in result
    # None-content part excluded
    assert result.count("user:") == 1


def test_format_parts_keeps_last_20():
    parts = [_part("user", f"msg {i}") for i in range(30)]
    lines = _format_parts(parts).strip().split("\n")
    assert len(lines) == 20
    assert "msg 10" in lines[0]
    assert "msg 29" in lines[-1]


def test_schedule_counter_evicts_at_cap():
    """LRU eviction keeps the dict bounded instead of clearing all entries."""
    _schedule_counter.clear()
    for i in range(_MAX_TRACKED_CONVERSATIONS + 1):
        _schedule_counter[f"c{i}"] = 1

    _lru_touch(_schedule_counter, "new", 1)

    assert len(_schedule_counter) <= _MAX_TRACKED_CONVERSATIONS
    assert "new" in _schedule_counter
    assert "c0" not in _schedule_counter
    _schedule_counter.clear()


# --- _scope_tag -----------------------------------------------------------


def test_scope_tag_user_only():
    assert _scope_tag(True, False) == "scope:user"


def test_scope_tag_agent_only():
    assert _scope_tag(False, True) == "scope:agent"


def test_scope_tag_both():
    assert _scope_tag(True, True) == "scope:both"


def test_scope_tag_neither():
    assert _scope_tag(False, False) is None


# --- _resolve_agent_label ------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_agent_label_returns_name_from_db():
    db = SimpleNamespace(get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")))
    label = await _resolve_agent_label(db, "agent-123")
    assert label == "EmailsAgent"
    db.get_agent.assert_awaited_once_with("agent-123")


@pytest.mark.asyncio
async def test_resolve_agent_label_falls_back_when_missing():
    db = SimpleNamespace(get_agent=AsyncMock(return_value=None))
    assert await _resolve_agent_label(db, "agent-missing") == "agent-missing"


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionError("db down"),
        RuntimeError("transient"),
        OSError("network"),
        # SQLAlchemyError-style failure path: get_agent raises sqlalchemy.exc.SQLAlchemyError
        # in postgresql.py. The helper must degrade for any DB layer error, not just
        # the network-level ones, so we verify a plain Exception subclass too.
        Exception("any DB layer failure"),
    ],
)
@pytest.mark.asyncio
async def test_resolve_agent_label_falls_back_on_db_error(exc):
    db = SimpleNamespace(get_agent=AsyncMock(side_effect=exc))
    assert await _resolve_agent_label(db, "agent-xyz") == "agent-xyz"


@pytest.mark.asyncio
async def test_resolve_agent_label_falls_back_on_blank_name():
    db = SimpleNamespace(get_agent=AsyncMock(return_value=SimpleNamespace(name="")))
    assert await _resolve_agent_label(db, "agent-blank") == "agent-blank"


# --- prompt template + schema --------------------------------------------


def test_4_block_prompt_template_renders_with_all_sections():
    rendered = _CREATION_PROMPT_WITH_AGENT.format(
        agent_label="EmailsAgent",
        current_user_core="prefers concise answers",
        current_user_archival="- Q2 priority: ship SOC2",
        current_agent_core="(empty)",
        current_agent_archival="(empty)",
        conversation="user: please draft a friendly reply\nagent: drafted",
    )
    assert "EmailsAgent" in rendered
    assert "prefers concise answers" in rendered
    assert "Q2 priority: ship SOC2" in rendered
    # Both routing rules must surface in the prompt.
    assert "USER scope" in rendered
    assert "AGENT scope" in rendered
    assert "When unsure, prefer USER scope" in rendered


def test_4_block_schema_requires_five_fields():
    schema = _MEMORY_UPDATE_SCHEMA_WITH_AGENT["json_schema"]["schema"]
    assert schema["properties"].keys() == {
        "unchanged",
        "user_core",
        "user_archival",
        "agent_core",
        "agent_archival",
    }
    assert set(schema["required"]) == {
        "unchanged",
        "user_core",
        "user_archival",
        "agent_core",
        "agent_archival",
    }
    assert schema["additionalProperties"] is False


# --- _create() integration: exercise the closure end-to-end --------------


@pytest.fixture(autouse=True)
def _reset_state():
    _schedule_counter.clear()
    _last_creation_count.clear()
    _suppressed_conversations.clear()
    yield
    _schedule_counter.clear()
    _last_creation_count.clear()
    _suppressed_conversations.clear()


def _block(content: str, updated_at: str = "2026-01-01T00:00:00") -> SimpleNamespace:
    return SimpleNamespace(content=content, updated_at=updated_at)


def _llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _conversation_parts(n: int = 8) -> list[SimpleNamespace]:
    return [_part("user" if i % 2 == 0 else "agent", f"msg {i}") for i in range(n)]


def _patch_sleep_time_runtime(monkeypatch, *, captured_coros: list) -> None:
    """Replace fire_and_forget with capture, skip the 30s sleep, and stub Redis.

    Module-level symbols (``fire_and_forget``, ``asyncio``, ``_get_redis``,
    ``get_tenant_id``) are bound at import time and live on
    ``framework.memory.sleep_time``. The other context-mutation helpers
    (``set_full_context``, ``set_current_tenant``, ``get_database``) are
    imported lazily inside ``_create()``, so we patch them on their source
    modules instead.
    """

    def _capture(coro, *, description, on_error=None):  # noqa: ARG001
        captured_coros.append(coro)
        return None

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(sleep_time, "fire_and_forget", _capture)
    monkeypatch.setattr(sleep_time.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(sleep_time, "_get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "get_tenant_id", lambda: "tenant-1")
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", AsyncMock())

    def _noop_set_full_context(**_kwargs):
        return None

    def _noop_set_current_tenant(*_args):
        return None

    monkeypatch.setattr("framework.context.tool_context.set_full_context", _noop_set_full_context)
    monkeypatch.setattr("framework.database.connection.set_current_tenant", _noop_set_current_tenant)


@pytest.mark.asyncio
async def test_schedule_invokes_wiki_curation_after_memory_review(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    wiki_mock = AsyncMock()
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        return _block("old core" if block_type == "core" else "- old archival")

    llm_mock = AsyncMock(return_value=_llm_response({"unchanged": True, "core": "", "archival": ""}))

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-wiki", "u1", "tenant-1", agent_id=None)
        await captured[0]

    wiki_mock.assert_awaited_once()
    assert wiki_mock.await_args.kwargs["conversation_id"] == "conv-wiki"
    assert wiki_mock.await_args.kwargs["user_id"] == "u1"
    assert "msg 0" in wiki_mock.await_args.kwargs["conversation_text"]


@pytest.mark.asyncio
async def test_schedule_reviews_after_one_completed_turn(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    wiki_mock = AsyncMock()
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2)))

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        return _block("old core" if block_type == "core" else "- old archival")

    llm_mock = AsyncMock(return_value=_llm_response({"unchanged": True, "core": "", "archival": ""}))

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-one-turn", "u1", "tenant-1", agent_id=None)
        await captured[0]

    llm_mock.assert_awaited_once()
    wiki_mock.assert_awaited_once()
    assert _last_creation_count["conv-one-turn"] == 2


@pytest.mark.asyncio
async def test_explicit_memory_suppression_still_invokes_wiki_curation(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    wiki_mock = AsyncMock()
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)
    _suppressed_conversations["conv-suppressed-wiki"] = True

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with patch("framework.database.connection.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-suppressed-wiki", "u1", "tenant-1", agent_id=None)
        await captured[0]

    wiki_mock.assert_awaited_once()
    assert _last_creation_count["conv-suppressed-wiki"] == 6
    assert "conv-suppressed-wiki" not in _suppressed_conversations


@pytest.mark.asyncio
async def test_create_user_only_path_writes_two_blocks(monkeypatch):
    """When agent_id is None, the 2-block path runs and writes user-scope only."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        if block_type == "core":
            return _block("old core")
        return _block("- old archival")

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    llm_mock = AsyncMock(
        return_value=_llm_response({"unchanged": False, "core": "new core", "archival": "- new archival"})
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        assert len(captured) == 1
        await captured[0]

    cas_mock.assert_awaited_once()
    user_id_arg, updates = cas_mock.await_args.args
    assert user_id_arg == "u1"
    # 2-block path: every update must be user scope, no agent_id
    assert {(u.block_type, u.scope, u.agent_id) for u in updates} == {
        ("core", "user", None),
        ("archival", "user", None),
    }


@pytest.mark.asyncio
async def test_create_agent_path_writes_four_blocks(monkeypatch):
    """When agent_id is set, 4-block path fetches all four blocks and writes
    only the changed ones across both scopes."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    fetched: list[tuple] = []

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        fetched.append((block_type, scope, agent_id))
        if scope == "user" and block_type == "core":
            return _block("old user core")
        if scope == "user" and block_type == "archival":
            return _block("- old user archival")
        if scope == "agent" and block_type == "core":
            return _block("old agent core")
        return _block("- old agent archival")

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "new user core",
                "user_archival": "- new user archival",
                "agent_core": "new agent core",
                "agent_archival": "- new agent archival",
            }
        )
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-agent", "u1", "tenant-1", agent_id="agent-emails")
        assert len(captured) == 1
        await captured[0]

    # All four blocks must be fetched.
    assert set(fetched) == {
        ("core", "user", None),
        ("archival", "user", None),
        ("core", "agent", "agent-emails"),
        ("archival", "agent", "agent-emails"),
    }

    # CAS receives one update per changed block, with the right scope/agent_id.
    cas_mock.assert_awaited_once()
    _, updates = cas_mock.await_args.args
    triples = {(u.block_type, u.scope, u.agent_id) for u in updates}
    assert triples == {
        ("core", "user", None),
        ("archival", "user", None),
        ("core", "agent", "agent-emails"),
        ("archival", "agent", "agent-emails"),
    }
    # Each update is a real MemoryUpdate (not a dict) so postgresql layer
    # gets the right named-tuple contract from PR1.
    assert all(isinstance(u, MemoryUpdate) for u in updates)


@pytest.mark.asyncio
async def test_create_agent_path_only_writes_changed_blocks(monkeypatch):
    """If the LLM only changes user_core, only that block goes into the CAS list."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        if scope == "user" and block_type == "core":
            return _block("old user core")
        if scope == "user" and block_type == "archival":
            return _block("- old user archival")
        if scope == "agent" and block_type == "core":
            return _block("agent core stays")
        return _block("- agent archival stays")

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "rewritten user core",
                "user_archival": "- old user archival",
                "agent_core": "agent core stays",
                "agent_archival": "- agent archival stays",
            }
        )
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-1", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    cas_mock.assert_awaited_once()
    _, updates = cas_mock.await_args.args
    assert len(updates) == 1
    assert (updates[0].block_type, updates[0].scope) == ("core", "user")
    assert updates[0].content == "rewritten user core"


@pytest.mark.asyncio
async def test_create_agent_path_empty_string_preserves_existing(monkeypatch):
    """Empty-string sentinel for any of the four sections preserves the existing block."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        if scope == "user" and block_type == "core":
            return _block("preserved user core")
        if scope == "user" and block_type == "archival":
            return _block("- preserved user archival")
        if scope == "agent" and block_type == "core":
            return _block("preserved agent core")
        return _block("- preserved agent archival")

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    # LLM returns "" for every section EXCEPT agent_archival — only that
    # block should be written; the others must stay at their current
    # content (i.e. produce no MemoryUpdate entries).
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "",
                "user_archival": "",
                "agent_core": "",
                "agent_archival": "- new agent archival entry",
            }
        )
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-2", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    cas_mock.assert_awaited_once()
    _, updates = cas_mock.await_args.args
    assert len(updates) == 1
    assert (updates[0].block_type, updates[0].scope, updates[0].agent_id) == (
        "archival",
        "agent",
        "agent-emails",
    )
    assert updates[0].content == "- new agent archival entry"


@pytest.mark.asyncio
async def test_create_agent_path_cas_conflict_emits_scope_both(monkeypatch):
    """When both user and agent blocks change but CAS rejects, the
    skipped_cas_conflict outcome carries scope:both."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        if scope == "user" and block_type == "core":
            return _block("old user core")
        if scope == "user" and block_type == "archival":
            return _block("- old user archival")
        if scope == "agent" and block_type == "core":
            return _block("old agent core")
        return _block("- old agent archival")

    cas_mock = AsyncMock(return_value=None)  # CAS conflict
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "new user core",
                "user_archival": "- old user archival",
                "agent_core": "new agent core",
                "agent_archival": "- old agent archival",
            }
        )
    )
    metric_calls: list[tuple[str, list[str] | None]] = []

    def _capture_metric(name, tags=None):
        metric_calls.append((name, list(tags) if tags else None))

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
        patch("framework.memory.sleep_time.safe_increment", new=_capture_metric),
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-3", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    cas_mock.assert_awaited_once()
    # The metric pipeline must show outcome:skipped_cas_conflict + scope:both.
    assert any(
        name == "sleep_time_memory"
        and tags is not None
        and "outcome:skipped_cas_conflict" in tags
        and "scope:both" in tags
        for name, tags in metric_calls
    ), metric_calls


@pytest.mark.asyncio
async def test_create_agent_path_oversize_agent_archival_aborts(monkeypatch):
    """An oversize agent-archival block aborts the write before the CAS call."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        if scope == "user" and block_type == "core":
            return _block("old user core")
        if scope == "user" and block_type == "archival":
            return _block("- old user archival")
        if scope == "agent" and block_type == "core":
            return _block("old agent core")
        return _block("- old agent archival")

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    # archival limit is 8000; produce 8001 chars to trigger oversize abort.
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "fine",
                "user_archival": "fine",
                "agent_core": "fine",
                "agent_archival": "x" * 8001,
            }
        )
    )
    metric_calls: list[tuple[str, list[str] | None]] = []

    def _capture_metric(name, tags=None):
        metric_calls.append((name, list(tags) if tags else None))

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
        patch("framework.memory.sleep_time.safe_increment", new=_capture_metric),
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-4", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    cas_mock.assert_not_awaited()
    assert any(
        name == "sleep_time_memory" and tags is not None and "outcome:skipped_oversize" in tags
        for name, tags in metric_calls
    ), metric_calls


@pytest.mark.asyncio
async def test_create_user_only_cas_conflict_emits_scope_user(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
    )

    async def _fake_get_db():
        return fake_db

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        return _block("old core" if block_type == "core" else "- old archival")

    cas_mock = AsyncMock(return_value=None)
    llm_mock = AsyncMock(
        return_value=_llm_response({"unchanged": False, "core": "new core", "archival": "- old archival"})
    )
    metric_calls: list[tuple[str, list[str] | None]] = []

    def _capture_metric(name, tags=None):
        metric_calls.append((name, list(tags) if tags else None))

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
        patch("framework.memory.sleep_time.safe_increment", new=_capture_metric),
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-5", "u1", "tenant-1", agent_id=None)
        await captured[0]

    assert any(
        name == "sleep_time_memory"
        and tags is not None
        and "outcome:skipped_cas_conflict" in tags
        and "scope:user" in tags
        for name, tags in metric_calls
    ), metric_calls


@pytest.mark.asyncio
async def test_create_agent_path_propagates_expected_updated_at(monkeypatch):
    """Each block's pre-LLM updated_at must flow into the matching MemoryUpdate
    so a concurrent edit during the LLM call rejects this write via CAS."""
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    block_timestamps = {
        ("core", "user"): "2026-01-01T00:00:00",
        ("archival", "user"): "2026-01-02T00:00:00",
        ("core", "agent"): "2026-01-03T00:00:00",
        ("archival", "agent"): "2026-01-04T00:00:00",
    }

    async def _fake_get_block(user_id, block_type, *, scope="user", agent_id=None):  # noqa: ARG001
        return _block(f"{scope} {block_type} content", updated_at=block_timestamps[(block_type, scope)])

    cas_mock = AsyncMock(return_value=[SimpleNamespace()])
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "unchanged": False,
                "user_core": "new user core",
                "user_archival": "- new user archival",
                "agent_core": "new agent core",
                "agent_archival": "- new agent archival",
            }
        )
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.get_memory_block", new=_fake_get_block),
        patch("framework.memory.memory_service.cas_update_memory_blocks_atomic", new=cas_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-6", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    _, updates = cas_mock.await_args.args
    by_key = {(u.block_type, u.scope): u.expected_updated_at for u in updates}
    assert by_key == block_timestamps
