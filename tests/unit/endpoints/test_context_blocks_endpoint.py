from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
import pytest

from app.endpoints import context_blocks
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import (
    clear_context,
    get_agent_id,
    get_artifacts,
    get_bearer_token,
    get_knowledge_bases,
    get_personalization,
    get_skills,
    get_tenant_id,
    get_tools,
    get_user_id,
)
from framework.prompts.block_registry import PromptBlockRegistration
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


async def _builder() -> str:
    return "unused"


async def test_context_blocks_request_rejects_malformed_runtime_scope_values():
    with pytest.raises(ValidationError, match="cannot contain leading or trailing whitespace"):
        context_blocks.ContextBlocksBuildRequest(names=[" personalization "])

    with pytest.raises(ValidationError, match="duplicate value 'kb-a'"):
        context_blocks.ContextBlocksBuildRequest(knowledge_bases=["kb-a", "kb-a"])


def _agent(tool_names: list[str] | None = None) -> SimpleNamespace:
    catalog = frozenset(tool_names or [])
    return SimpleNamespace(
        name="RuntimeAgent",
        role="agent",
        _db_agent_id="agent-db-id",
        resolve_selected_tool_names=lambda _selected, _catalog=catalog: set(_catalog),
    )


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|context-user"),
        email="context@example.com",
        tenant_name="tenant-test",
        name="Context User",
    )


def _credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="token-123")


def _reg(
    name: str,
    *,
    content: str | None = None,
    order: int | None = None,
    ttl: int | None = 300,
    category: str = "context",
    scope: str = "conversation",
    mode: str = "cached",
    no_cache: bool = False,
) -> PromptBlockRegistration:
    return PromptBlockRegistration(
        name=name,
        description=f"{name} description",
        agents=["RuntimeAgent"],
        content=content,
        builder=None if content is not None else _builder,
        ttl=ttl,
        category=category,  # type: ignore[arg-type]
        order=order,
        configurable=True,
        scope=scope,  # type: ignore[arg-type]
        mode=mode,  # type: ignore[arg-type]
        no_cache=no_cache,
        scope_key=None if no_cache else (lambda: "scope" if name.startswith("available_") else ""),
    )


@pytest.fixture(autouse=True)
def _clear_tool_context(monkeypatch):
    async def _load_db_prompt_blocks(_agent_name: str, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        assert include_disabled is True
        return []

    monkeypatch.setattr(context_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)
    clear_context()
    yield
    clear_context()


async def test_list_context_blocks_returns_session_metadata_without_content(monkeypatch):
    calls: list[dict[str, Any]] = []

    async def _get_agent_by_id(agent_id: str):
        assert agent_id == "agent-db-id"
        return _agent()

    def _list(agent_name: str, **kwargs: Any) -> list[PromptBlockRegistration]:
        calls.append({"agent_name": agent_name, **kwargs})
        if kwargs.get("block_type") != "dynamic":
            return [_reg("agent_block", content="agent content")]
        return [
            _reg("runtime_static", content="secret static content", order=2),
            _reg("available_skills", order=1, category="capabilities"),
        ]

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)

    result = await context_blocks.list_context_blocks("agent-db-id")

    assert calls == [
        {
            "agent_name": "RuntimeAgent",
            "role": "agent",
            "block_type": "dynamic",
            "renderable_only": True,
        }
    ]
    assert result["agent_id"] == "agent-db-id"
    assert result["agent_name"] == "RuntimeAgent"
    assert [block["name"] for block in result["blocks"]] == ["available_skills", "runtime_static"]

    available_skills = result["blocks"][0]
    assert available_skills["type"] == "dynamic"
    assert available_skills["cache"] == {"enabled": True, "scope_aware": True}
    assert available_skills["category"] == "capabilities"

    runtime_static = result["blocks"][1]
    assert runtime_static["type"] == "static"
    assert runtime_static["content_length"] == len("secret static content")
    assert runtime_static["content_redacted"] is True
    assert "content" not in runtime_static


async def test_build_context_blocks_binds_runtime_scope_and_redacts_content(monkeypatch):
    build_calls: list[dict[str, Any]] = []

    async def _get_agent_by_id(_agent_id: str):
        return _agent(tool_names=["load_wiki", "retrieval"])

    async def _load_user_settings(user_id: str) -> dict[str, Any]:
        assert user_id == canonical_test_user_id("auth0|context-user")
        return {
            "personalization": {
                "voice": "friendly",
                "style": "balanced",
                "verbosity": "medium",
                "customInstructions": "Prefer examples.",
                "aboutUser": "Sales leader",
            }
        }

    def _list(agent_name: str, **kwargs: Any) -> list[PromptBlockRegistration]:
        assert agent_name == "RuntimeAgent"
        assert kwargs == {"role": "agent", "block_type": "dynamic", "renderable_only": True}
        return [
            _reg("personalization", order=1),
            _reg("available_artifacts", order=2, category="capabilities"),
        ]

    async def _build_blocks(
        agent_name: str,
        *,
        block_type: str | None = None,
        names: list[str] | None = None,
        raise_on_error: bool = False,
        **_kwargs: Any,
    ):
        block_name = names[0] if names else ""
        build_calls.append(
            {
                "agent_name": agent_name,
                "block_type": block_type,
                "names": list(names or []),
                "raise_on_error": raise_on_error,
                "bearer_token": get_bearer_token(),
                "tenant_id": get_tenant_id(),
                "user_id": get_user_id(),
                "agent_id": get_agent_id(),
                "skills": get_skills(),
                "artifacts": get_artifacts(),
                "knowledge_bases": get_knowledge_bases(),
                "personalization": get_personalization(),
                "available_tool_names": get_tools(),
            }
        )
        return {block_name: f"{block_name} rendered secret"}

    async def _resolve_requested_agent_knowledge_base_scope(**kwargs):
        requested = kwargs.get("requested_kb_ids")
        return None if requested is None else list(requested)

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(
        context_blocks,
        "resolve_requested_agent_knowledge_base_scope",
        _resolve_requested_agent_knowledge_base_scope,
    )
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "build_blocks", _build_blocks)

    request = context_blocks.ContextBlocksBuildRequest(
        names=["personalization", "available_artifacts", "agent_only_block"],
        skills=["skill-a"],
        artifacts=[],
        knowledge_bases=["kb-a", "kb-b"],
    )
    result = await context_blocks.build_context_blocks(
        "agent-db-id",
        current_user=_user(),
        credentials=_credentials(),
        request=request,
    )

    assert result["status"] == "partial"
    assert result["include_content"] is False
    assert [call["names"] for call in build_calls] == [["personalization"], ["available_artifacts"]]
    assert all(call["block_type"] == "dynamic" for call in build_calls)
    assert all(call["raise_on_error"] is True for call in build_calls)
    assert all(call["agent_name"] == "RuntimeAgent" for call in build_calls)
    assert all(call["bearer_token"] == "token-123" for call in build_calls)
    assert all(call["tenant_id"] == "tenant-test" for call in build_calls)
    assert all(call["user_id"] == canonical_test_user_id("auth0|context-user") for call in build_calls)
    assert all(call["agent_id"] == "agent-db-id" for call in build_calls)
    assert all(call["skills"] == ["skill-a"] for call in build_calls)
    assert all(call["artifacts"] == [] for call in build_calls)
    assert all(call["knowledge_bases"] == ["kb-a", "kb-b"] for call in build_calls)
    assert all(call["personalization"] is None for call in build_calls)
    assert all(call["available_tool_names"] == frozenset({"load_wiki", "retrieval"}) for call in build_calls)

    by_name = {block["name"]: block for block in result["blocks"]}
    assert by_name["personalization"]["status"] == "ok"
    assert by_name["personalization"]["content_redacted"] is True
    assert by_name["personalization"]["content_included"] is False
    assert by_name["personalization"]["content_length"] == len("personalization rendered secret")
    assert "content" not in by_name["personalization"]
    assert by_name["agent_only_block"]["status"] == "not_found"


async def test_build_context_blocks_can_include_content(monkeypatch):
    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _load_user_settings(_user_id: str) -> dict[str, Any]:
        return {}

    def _list(_agent_name: str, **_kwargs: Any) -> list[PromptBlockRegistration]:
        return [_reg("personalization", order=1)]

    async def _build_blocks(_agent_name: str, *, names: list[str] | None = None, **_kwargs: Any):
        return {names[0]: "visible content"}

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "build_blocks", _build_blocks)

    result = await context_blocks.build_context_blocks(
        "agent-db-id",
        current_user=_user(),
        credentials=_credentials(),
        request=context_blocks.ContextBlocksBuildRequest(names=["personalization"], include_content=True),
    )

    assert result["status"] == "ok"
    assert result["blocks"][0]["content_included"] is True
    assert result["blocks"][0]["content_redacted"] is False
    assert result["blocks"][0]["content"] == "visible content"


async def test_preload_context_blocks_returns_per_block_status(monkeypatch):
    build_calls: list[dict[str, Any]] = []

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _load_user_settings(_user_id: str) -> dict[str, Any]:
        return {}

    def _list(_agent_name: str, **kwargs: Any) -> list[PromptBlockRegistration]:
        assert kwargs == {"role": "agent", "block_type": "dynamic", "renderable_only": True}
        return [
            _reg("ok_block", order=1),
            _reg("empty_block", order=2),
            _reg("error_block", order=3),
        ]

    async def _build_blocks(
        agent_name: str,
        *,
        block_type: str | None = None,
        names: list[str] | None = None,
        raise_on_error: bool = False,
        **_kwargs: Any,
    ):
        block_name = names[0] if names else ""
        build_calls.append(
            {
                "agent_name": agent_name,
                "block_type": block_type,
                "names": list(names or []),
                "raise_on_error": raise_on_error,
                "skills": get_skills(),
                "artifacts": get_artifacts(),
                "knowledge_bases": get_knowledge_bases(),
            }
        )
        if block_name == "error_block":
            raise RuntimeError("boom")
        if block_name == "empty_block":
            return {}
        return {block_name: "warm content"}

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "build_blocks", _build_blocks)

    result = await context_blocks.preload_context_blocks(
        "agent-db-id",
        current_user=_user(),
        credentials=_credentials(),
        request=context_blocks.ContextBlocksBuildRequest(skills=["skill-warm"], artifacts=["artifact-warm"]),
    )

    assert result["status"] == "partial"
    assert result["include_content"] is False
    assert {block["name"]: block["status"] for block in result["blocks"]} == {
        "ok_block": "ok",
        "empty_block": "empty",
        "error_block": "error",
    }
    assert [call["names"] for call in build_calls] == [["ok_block"], ["empty_block"], ["error_block"]]
    assert all(call["block_type"] == "dynamic" for call in build_calls)
    assert all(call["raise_on_error"] is True for call in build_calls)
    assert all(call["skills"] == ["skill-warm"] for call in build_calls)
    assert all(call["artifacts"] == ["artifact-warm"] for call in build_calls)
    assert all(call["knowledge_bases"] is None for call in build_calls)


async def test_preload_context_blocks_skips_non_preloadable_blocks(monkeypatch):
    build_calls: list[list[str] | None] = []

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _load_user_settings(_user_id: str) -> dict[str, Any]:
        return {}

    def _list(_agent_name: str, **kwargs: Any) -> list[PromptBlockRegistration]:
        assert kwargs == {"role": "agent", "block_type": "dynamic", "renderable_only": True}
        return [
            _reg("cached_context", order=1),
            _reg("turn_context", order=2, scope="turn"),
            _reg("realtime_context", order=3, mode="real_time"),
            _reg("no_cache_context", order=4, no_cache=True),
        ]

    async def _build_blocks(
        _agent_name: str,
        *,
        names: list[str] | None = None,
        **_kwargs: Any,
    ):
        build_calls.append(list(names) if names else None)
        block_name = names[0] if names else ""
        return {block_name: "warm content"}

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "build_blocks", _build_blocks)

    result = await context_blocks.preload_context_blocks(
        "agent-db-id",
        current_user=_user(),
        credentials=_credentials(),
        request=context_blocks.ContextBlocksBuildRequest(
            names=["cached_context", "turn_context", "realtime_context", "no_cache_context"]
        ),
    )

    assert result["status"] == "ok"
    assert result["preloadable_only"] is True
    assert build_calls == [["cached_context"]]
    assert {block["name"]: block["status"] for block in result["blocks"]} == {
        "cached_context": "ok",
        "turn_context": "not_preloadable",
        "realtime_context": "not_preloadable",
        "no_cache_context": "not_preloadable",
    }


async def test_preload_context_blocks_respects_prompt_block_metadata_overrides(monkeypatch):
    build_calls: list[list[str] | None] = []

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _load_user_settings(_user_id: str) -> dict[str, Any]:
        return {}

    async def _load_db_prompt_blocks(_agent_name: str, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        assert include_disabled is True
        return [
            {
                "name": "turn_context",
                "type": "dynamic",
                "mode": "cached",
                "scope": "conversation",
                "order": 1,
                "enabled": True,
            },
            {
                "name": "cached_context",
                "type": "dynamic",
                "mode": "cached",
                "scope": "conversation",
                "order": 2,
                "enabled": True,
            },
        ]

    def _list(agent_name: str | None, **kwargs: Any) -> list[PromptBlockRegistration]:
        assert agent_name is None
        assert kwargs == {"role": None, "block_type": "dynamic", "renderable_only": True}
        return [
            _reg("cached_context", order=10),
            _reg("turn_context", order=20, scope="turn"),
        ]

    async def _build_blocks(
        _agent_name: str,
        *,
        names: list[str] | None = None,
        metadata_overrides: dict[str, dict[str, Any]] | None = None,
        **_kwargs: Any,
    ):
        assert metadata_overrides is not None
        build_calls.append(list(names) if names else None)
        block_name = names[0] if names else ""
        return {block_name: "preloaded content"}

    monkeypatch.setattr(context_blocks, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(context_blocks, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(context_blocks, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "list", _list)
    monkeypatch.setattr(context_blocks.prompt_block_registry, "build_blocks", _build_blocks)

    result = await context_blocks.preload_context_blocks(
        "agent-db-id",
        current_user=_user(),
        credentials=_credentials(),
        request=context_blocks.ContextBlocksBuildRequest(names=["cached_context", "turn_context"]),
    )

    assert result["status"] == "ok"
    assert build_calls == [["turn_context"], ["cached_context"]]
    assert [block["name"] for block in result["blocks"]] == ["turn_context", "cached_context"]


async def test_bind_runtime_omits_wiki_block_when_agent_lacks_load_wiki(monkeypatch):
    """The build seam binds the agent's tool catalog before rendering, so a
    tool-gated block (available_wiki) renders exactly as the live prompt does:
    omitted when the agent cannot call ``load_wiki``."""
    from framework.models.enums import ExecutionType
    from framework.prompts.block_registry import prompt_block_registry

    async def _no_kb_scope(**_kwargs: Any):
        return None

    async def _empty_settings(_user_id: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(context_blocks, "_load_user_settings", _empty_settings)
    monkeypatch.setattr(context_blocks, "resolve_requested_agent_knowledge_base_scope", _no_kb_scope)

    clear_context()
    try:
        # Agent whose enabled catalog does NOT include load_wiki.
        await context_blocks._bind_context_block_runtime(
            agent=_agent(tool_names=["retrieval"]),
            current_user=_user(),
            credentials=_credentials(),
            request=context_blocks.ContextBlocksBuildRequest(),
        )
        assert get_tools() == frozenset({"retrieval"})

        wiki_reg = prompt_block_registry.get_block("available_wiki")
        assert wiki_reg is not None
        block = await context_blocks._build_one_block(
            agent_name="RuntimeAgent",
            role=ExecutionType.AGENT,
            registration=wiki_reg,
            include_content=True,
        )
        assert block["status"] == "empty"
        assert "content" not in block
    finally:
        clear_context()
