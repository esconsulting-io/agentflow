#!/usr/bin/env python3
"""Deterministic ASGI coverage for prompt configuration endpoints."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import prompts as prompts_endpoints
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import MAIN_AGENT_NAME
from framework.execution.runtime_context import RuntimeContext
from framework.personalization import extract_personalization
from framework.prompts.configuration import (
    CUSTOM_INSTRUCTIONS_BLOCK_ID,
    static_block_ids_with_custom_instructions,
    validate_prompt_block_ids,
    validate_prompt_custom_instructions,
)
from framework.prompts.runtime_blocks import RuntimePromptBlockGroups, compose_user_content_with_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.api, pytest.mark.asyncio, pytest.mark.sub_agents]

PRIMARY_AGENT_ID = "agent-1"
PRIMARY_SUBAGENT_ID = "subagent-1"
MISSING_AGENT_ID = "agent-missing"
MISSING_BLOCK_ID = "missing-block"
MISSING_SUBAGENT_ID = "missing-subagent"


class FakePromptBlock:
    def __init__(
        self,
        block_id: str,
        name: str,
        category: str,
        content: str,
        block_type: str,
        *,
        description: str = "",
        enabled: bool = True,
        generator_function: str | None = None,
    ):
        self.category = category
        self.id = block_id
        self.block_type = block_type
        self._data = {
            "id": block_id,
            "name": name,
            "description": description,
            "category": category,
            "content": content,
            "block_type": block_type,
            "enabled": enabled,
            "generator_function": generator_function,
            "tags": [],
            "priority": 0,
        }

    def dict(self) -> dict[str, Any]:
        return dict(self._data)


class FakeAgent:
    def __init__(self, name: str):
        self.name = name
        self.role = "sub_agent" if name == "PromptSubAgent" else "agent"
        self._db_agent_id: str | None = None
        self.sub_agents: dict[str, FakeAgent] = {}
        self.system_message_requests: list[RuntimeContext] = []

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
        return set()

    def _build_system_messages(self, request_context: RuntimeContext) -> list[dict[str, str]]:
        self.system_message_requests.append(request_context.copy())
        personalization = request_context.personalization or {}
        prompt_config = request_context.prompt_configs.get(self._db_agent_id or "", {})
        configured_blocks = prompt_config.get("static_block_ids", [])
        runtime_block_text = "\n".join(request_context.runtime_prompt_blocks.values())
        return [
            {"role": "system", "content": f"{self.name} base prompt"},
            {"role": "system", "content": f"voice={personalization.get('voice', 'default')}"},
            {"role": "system", "content": f"style={personalization.get('style', 'default')}"},
            {"role": "system", "content": f"verbosity={personalization.get('verbosity', 'medium')}"},
            {"role": "system", "content": f"user={request_context.user_name or ''}"},
            {"role": "system", "content": f"blocks={','.join(configured_blocks)}"},
            {"role": "system", "content": runtime_block_text},
        ]

    def _inject_runtime_context_into_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        request_context: RuntimeContext | None,
    ) -> list[dict[str, Any]]:
        if not messages or request_context is None:
            return messages
        updated = list(messages)
        for index in range(len(updated) - 1, -1, -1):
            if updated[index].get("role") == "user":
                user_message = dict(updated[index])
                user_message["content"] = compose_user_content_with_runtime_context(
                    user_message.get("content"),
                    prefixes=request_context.user_prompt_prefix_blocks,
                    context_blocks=["preview-datetime"],
                    reminders=request_context.user_prompt_reminder_blocks,
                )
                updated[index] = user_message
                break
        return updated


class InMemorySettingsService:
    def __init__(self) -> None:
        self._settings: dict[str, dict[str, Any]] = {}
        self.update_calls: list[tuple[str, dict[str, Any]]] = []

    def _default_settings(self) -> dict[str, Any]:
        return {
            "personalization": {
                "voice": "friendly",
                "style": "balanced",
                "verbosity": "medium",
                "customInstructions": "Prefer concise, structured answers.",
                "aboutUser": "Prompt Tester",
            }
        }

    async def get_settings(self, user_id: str) -> dict[str, Any]:
        settings = self._settings.setdefault(user_id, self._default_settings())
        return settings

    async def update_user_settings(self, user_id: str, payload: dict[str, Any]) -> None:
        current = await self.get_settings(user_id)
        self.update_calls.append((user_id, payload))
        for key, value in payload.items():
            current[key] = deepcopy(value)


class InMemoryPromptConfigService:
    def __init__(self) -> None:
        self._configs: dict[str, dict[str, dict[str, Any]]] = {}
        self._default_configs: dict[str, dict[str, Any]] = {}

    def _runtime_config(self, config: dict[str, Any]) -> dict[str, Any]:
        custom_instructions = config.get("custom_instructions")
        return {
            **deepcopy(config),
            "static_block_ids": static_block_ids_with_custom_instructions(
                config.get("static_block_ids", []),
                custom_instructions,
            ),
            "dynamic_block_ids": validate_prompt_block_ids(
                config.get("dynamic_block_ids", []), field_name="dynamic_block_ids"
            ),
            "custom_instructions": custom_instructions,
        }

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        user_config = self._configs.get(user_id, {}).get(agent_id)
        if user_config is not None:
            return self._runtime_config(user_config)
        default_config = self._default_configs.get(agent_id)
        return self._runtime_config(default_config) if default_config is not None else None

    async def list_effective_prompt_configs(self, *, user_id: str) -> dict[str, dict[str, Any]]:
        resolved = {agent_id: self._runtime_config(config) for agent_id, config in self._default_configs.items()}
        resolved.update(
            {agent_id: self._runtime_config(config) for agent_id, config in self._configs.get(user_id, {}).items()}
        )
        return resolved

    async def upsert_user_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str,
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
        custom_instructions: str | None,
    ) -> SimpleNamespace:
        user_configs = self._configs.setdefault(user_id, {})
        validated_custom_instructions = validate_prompt_custom_instructions(custom_instructions)
        persisted_static_block_ids = static_block_ids_with_custom_instructions(
            static_block_ids,
            validated_custom_instructions,
        )
        validated_dynamic_block_ids = validate_prompt_block_ids(dynamic_block_ids, field_name="dynamic_block_ids")
        config = {
            "static_block_ids": persisted_static_block_ids,
            "dynamic_block_ids": validated_dynamic_block_ids,
            "custom_instructions": validated_custom_instructions,
            "last_updated": "2026-04-10T12:00:00Z",
        }
        user_configs[agent_id] = config
        return SimpleNamespace(
            static_block_ids=persisted_static_block_ids,
            dynamic_block_ids=validated_dynamic_block_ids,
            custom_instructions=validated_custom_instructions,
            updated_at=datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
        )

    async def delete_user_prompt_config(self, *, agent_id: str, user_id: str) -> bool:
        user_configs = self._configs.setdefault(user_id, {})
        return user_configs.pop(agent_id, None) is not None


@pytest.fixture
def prompt_api_harness(monkeypatch):
    settings_service = InMemorySettingsService()
    prompt_config_service = InMemoryPromptConfigService()
    primary_agent = FakeAgent("PromptAgent")
    sub_agent = FakeAgent("PromptSubAgent")
    primary_agent._db_agent_id = PRIMARY_AGENT_ID
    sub_agent._db_agent_id = PRIMARY_SUBAGENT_ID
    primary_agent.sub_agents[PRIMARY_SUBAGENT_ID] = sub_agent

    captures: dict[str, list[dict[str, Any]]] = {
        "preview_calls": [],
        "block_details_calls": [],
        "attachment_calls": [],
        "kb_calls": [],
        "vision_calls": [],
        "context_calls": [],
    }

    previous_user_override = app.dependency_overrides.get(get_current_user)
    recall_archival_mock = AsyncMock(return_value=None)

    async def _current_user() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|prompt-test-user"),
            email="prompt.tester@example.com",
            tenant_name="test-tenant",
            name="Prompt Tester",
        )

    async def _get_agent_by_id(agent_id: str) -> FakeAgent:
        if agent_id == PRIMARY_AGENT_ID:
            return primary_agent
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")

    async def _require_sub_agent(agent: FakeAgent, subagent_id: str) -> FakeAgent:
        sub_agent = agent.sub_agents.get(subagent_id)
        if sub_agent is None:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        return sub_agent

    async def _get_settings_service() -> InMemorySettingsService:
        return settings_service

    async def _get_prompt_config_service() -> InMemoryPromptConfigService:
        return prompt_config_service

    def _list_prompt_blocks(
        agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> list[FakePromptBlock]:
        blocks = [
            FakePromptBlock(
                "role",
                f"{agent_name} Role",
                "core",
                f"{agent_name} role content",
                "static",
                description="Role block",
            ),
            FakePromptBlock(
                "communication",
                f"{agent_name} Communication",
                "capabilities",
                f"{agent_name} communication content",
                "static",
                description="Communication block",
            ),
            FakePromptBlock(
                "catalog_context",
                f"{agent_name} Catalog Context",
                "context",
                f"{agent_name} catalog context",
                "dynamic",
                description="Catalog context block",
                generator_function="build_catalog_context_block",
            ),
            FakePromptBlock(
                "optional_context",
                f"{agent_name} Optional Context",
                "context",
                f"{agent_name} optional context",
                "dynamic",
                description="Optional context block",
                generator_function="build_optional_context_block",
            ),
            FakePromptBlock(
                CUSTOM_INSTRUCTIONS_BLOCK_ID,
                "Custom Instructions",
                "core",
                "",
                "static",
                description="Plain-language instructions added for this agent.",
            ),
        ]
        if prompt_block_overrides and prompt_block_overrides.get("role", {}).get("enabled") is False:
            blocks = [block for block in blocks if block.dict()["id"] != "role"]
        return blocks

    def _get_agent_defaults(agent_name: str) -> dict[str, Any]:
        return {
            "agent_name": agent_name,
            "static_block_ids": ["role", "communication", f"{agent_name}-custom"],
            "dynamic_block_ids": ["catalog_context"],
            "available_agents": ["PromptAgent", "PromptSubAgent"],
        }

    def _get_default_prompt_config(
        agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, list[str]]:
        static_block_ids = list(_get_agent_defaults(agent_name)["static_block_ids"])
        if prompt_block_overrides and prompt_block_overrides.get("role", {}).get("enabled") is False:
            static_block_ids.remove("role")
        return {
            "static_block_ids": static_block_ids,
            "dynamic_block_ids": ["catalog_context"],
        }

    def _get_configurable_dynamic_block_ids(
        _agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        dynamic_block_ids = ["catalog_context", "optional_context"]
        if prompt_block_overrides and prompt_block_overrides.get("catalog_context", {}).get("enabled") is False:
            dynamic_block_ids.remove("catalog_context")
        return dynamic_block_ids

    def _get_agent_blocks_with_overrides(
        agent_name: str,
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        static_block_ids = ["role", "communication", f"{agent_name}-custom"]
        if prompt_block_overrides and prompt_block_overrides.get("role", {}).get("enabled") is False:
            static_block_ids.remove("role")
        return static_block_ids

    def _validate_prompt_configuration(agent_name: str, blocks_config: dict[str, Any]) -> dict[str, Any]:
        static_block_ids = list(blocks_config.get("static_block_ids", []))

        warnings = []
        if "role" not in static_block_ids:
            warnings.append("Missing recommended core blocks: ['role']")
        if "communication" not in static_block_ids:
            warnings.append("Missing recommended core blocks: ['communication']")

        return {
            "valid": True,
            "errors": [],
            "warnings": warnings,
            "agent_name": agent_name,
        }

    def _build_prompt_preview(
        agent_name: str,
        static_block_ids: list[str],
        custom_instructions: str | None = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
        *,
        role: Any = None,
    ) -> dict[str, Any]:
        blocks_used = list(static_block_ids)
        captures["preview_calls"].append(
            {
                "agent_name": agent_name,
                "static_block_ids": list(static_block_ids),
                "custom_instructions": custom_instructions,
                "prompt_block_overrides": prompt_block_overrides or {},
            }
        )
        return {
            "preview": f"{agent_name} preview: {' | '.join(blocks_used)}",
            "full_prompt": f"{agent_name} full prompt: {' | '.join(blocks_used)}",
            "blocks_used": blocks_used,
            "estimated_tokens": 123,
            "metadata": {
                "agent_name": agent_name,
                "total_blocks": len(blocks_used),
            },
            "dynamic_analysis": {
                "dynamic_sections": {},
                "static_sections": {bid: {"type": "static"} for bid in blocks_used},
                "summary": {
                    "total_dynamic_sections": 0,
                    "total_static_sections": len(blocks_used),
                },
            },
        }

    def _get_block_details(
        block_id: str,
        agent_name: str = "default",
        *,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        captures["block_details_calls"].append(
            {
                "agent_name": agent_name,
                "block_id": block_id,
                "prompt_block_overrides": prompt_block_overrides or {},
            }
        )
        if block_id == "role":
            return {
                "id": block_id,
                "name": f"{agent_name} Role",
                "category": "core",
                "block_type": "static",
                "type": "static",
                "description": "Role block",
                "content": f"{agent_name}:role",
                "tags": [],
                "priority": 0,
                "enabled": True,
                "is_dynamic": False,
                "generator_function": None,
            }
        if block_id == "communication":
            return {
                "id": block_id,
                "name": f"{agent_name} Communication",
                "category": "capabilities",
                "block_type": "dynamic",
                "type": "dynamic",
                "description": "Communication block",
                "content": f"{agent_name}:communication",
                "tags": [],
                "priority": 0,
                "enabled": True,
                "is_dynamic": True,
                "generator_function": "build_communication_block",
            }
        return None

    async def _gather_authorized_attachment_contents(
        attachment_ids: list[str] | None,
        _current_user: AuthenticatedPrincipal,
    ) -> list[dict[str, Any]]:
        if not attachment_ids:
            return []
        captures["attachment_calls"].extend({"file_id": file_id, "tenant": "test-tenant"} for file_id in attachment_ids)
        return [
            {
                "metadata": {
                    "file_type": "txt",
                    "file_name": f"{file_id}.txt",
                },
                "content": f"attachment:{file_id}",
            }
            for file_id in attachment_ids
        ]

    def _build_user_content(
        enriched_text: str,
        file_contents: list[dict[str, Any]],
        model: str | None,
        image_detail: str | None,
        has_images: bool,
    ) -> str | list[dict[str, Any]]:
        captures["vision_calls"].append(
            {
                "text": enriched_text,
                "file_contents": file_contents,
                "model": model,
                "has_vision_model": bool(model),
                "image_detail": image_detail,
                "has_images": has_images,
            }
        )
        return enriched_text

    async def _resolve_requested_agent_knowledge_base_scope(
        *,
        agent_db_id: str | None,
        agent_name: str,
        requested_kb_ids: list[str] | None,
        current_user: AuthenticatedPrincipal,
    ) -> list[str] | None:
        return None if requested_kb_ids is None else list(requested_kb_ids)

    async def _search_knowledge_bases_by_ids(
        *,
        kb_ids: list[str],
        params: Any,
        limit: int | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        captures["kb_calls"].append(
            {
                "query": params.query,
                "kb_ids": list(kb_ids),
                "limit": limit,
                "search_type": params.search_type.value if hasattr(params.search_type, "value") else params.search_type,
                "similarity_threshold": params.similarity_threshold,
                "enable_query_rewrite": params.enable_query_rewrite,
            }
        )
        return {
            "results": [
                {
                    "kb_id": kb_ids[0],
                    "content": "kb-result",
                    "score": 0.91,
                }
            ],
            "total_results": 1,
        }

    def _build_llm_input_with_context_tags(
        message: str,
        kb_results: dict[str, Any] | None,
        file_contents: list[dict[str, Any]],
        entities: list[dict[str, Any]] | None = None,
    ) -> SimpleNamespace:
        captures["context_calls"].append(
            {
                "message": message,
                "kb_results": kb_results,
                "file_contents": file_contents,
                "entities": entities,
            }
        )
        kb_count = kb_results["total_results"] if kb_results else 0
        entity_count = len(entities or [])
        return SimpleNamespace(
            llm_input=f"{message} [kb={kb_count}] [files={len(file_contents)}] [entities={entity_count}]"
        )

    def _build_request_context(
        *,
        current_user: AuthenticatedPrincipal,
        agent_name: str | None = None,
        user_settings: dict[str, Any],
        client_timezone: str | None,
        user_profile: dict[str, Any] | None = None,
        prompt_configs: dict[str, Any] | None = None,
        session_context: dict[str, Any] | None = None,
    ) -> RuntimeContext:
        request_context = RuntimeContext(
            user_name=current_user.name,
            user_email=current_user.email,
            user_company=current_user.tenant_name,
            user_timezone=client_timezone,
        )
        personalization = extract_personalization(user_settings) if agent_name == MAIN_AGENT_NAME else None
        if personalization is not None:
            request_context.personalization = personalization
        if prompt_configs:
            request_context.prompt_configs = prompt_configs
        if user_profile:
            request_context.user_title = user_profile.get("title")
        return request_context

    async def _resolve_entities(_context_refs: list[dict[str, str]] | None) -> list[dict[str, Any]]:
        return [{"id": "entity-1"}] if _context_refs else []

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {"context": "snapshot"}, []

    async def _fetch_user_profile() -> dict[str, Any]:
        return {"title": "Prompt Tester"}

    async def _load_user_settings(user_id: str) -> dict[str, Any]:
        return await settings_service.get_settings(user_id)

    async def _set_request_tool_context(**_kwargs) -> None:
        return None

    async def _load_prompt_block_overrides(_agent_name: str) -> dict[str, dict[str, Any]]:
        return {}

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        include_disabled: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(prompts_endpoints, "require_sub_agent", _require_sub_agent)
    monkeypatch.setattr(prompts_endpoints, "get_prompt_config_service", _get_prompt_config_service)
    monkeypatch.setattr(prompts_endpoints, "list_prompt_blocks", _list_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "_get_default_prompt_config", _get_default_prompt_config)
    monkeypatch.setattr(prompts_endpoints, "get_agent_blocks_with_overrides", _get_agent_blocks_with_overrides)
    monkeypatch.setattr(prompts_endpoints, "get_configurable_dynamic_block_ids", _get_configurable_dynamic_block_ids)
    monkeypatch.setattr(prompts_endpoints, "validate_prompt_configuration", _validate_prompt_configuration)
    monkeypatch.setattr(prompts_endpoints, "build_static_prompt_preview", _build_prompt_preview)
    monkeypatch.setattr(prompts_endpoints, "get_block_details", _get_block_details)
    monkeypatch.setattr(
        prompts_endpoints,
        "gather_authorized_attachment_contents",
        _gather_authorized_attachment_contents,
    )
    monkeypatch.setattr(prompts_endpoints, "build_user_content", _build_user_content)
    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_requested_agent_knowledge_base_scope",
        _resolve_requested_agent_knowledge_base_scope,
    )
    monkeypatch.setattr(prompts_endpoints, "search_knowledge_bases_by_ids", _search_knowledge_bases_by_ids)
    monkeypatch.setattr(prompts_endpoints, "build_llm_input_with_context_tags", _build_llm_input_with_context_tags)

    async def _load_prompt_configs(user_id: str) -> dict[str, dict[str, Any]]:
        return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)

    monkeypatch.setattr(prompts_endpoints, "_build_request_context", _build_request_context)
    monkeypatch.setattr(prompts_endpoints, "_fetch_user_profile", _fetch_user_profile)
    monkeypatch.setattr(prompts_endpoints, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "_load_prompt_block_overrides", _load_prompt_block_overrides)
    monkeypatch.setattr(prompts_endpoints, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "_set_request_tool_context", _set_request_tool_context)
    monkeypatch.setattr(prompts_endpoints, "resolve_entities", _resolve_entities)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    recall_archival_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(prompts_endpoints, "recall_archival_for_memory_policy", recall_archival_mock)
    recall_conversations_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(prompts_endpoints, "recall_conversations_for_memory_policy", recall_conversations_mock)
    monkeypatch.setattr(prompts_endpoints, "get_default_vision_model", lambda: "vision-model")
    monkeypatch.setattr(prompts_endpoints.litellm, "token_counter", lambda **_kwargs: 321)
    app.dependency_overrides[get_current_user] = _current_user

    try:
        yield {
            "agent_id": PRIMARY_AGENT_ID,
            "subagent_id": PRIMARY_SUBAGENT_ID,
            "missing_agent_id": MISSING_AGENT_ID,
            "missing_block_id": MISSING_BLOCK_ID,
            "missing_subagent_id": MISSING_SUBAGENT_ID,
            "primary_agent": primary_agent,
            "sub_agent": sub_agent,
            "settings_service": settings_service,
            "prompt_config_service": prompt_config_service,
            "captures": captures,
            "recall_archival": recall_archival_mock,
            "recall_conversations": recall_conversations_mock,
        }
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override


async def _request(method: str, path: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("Authorization", "Bearer test-token")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kwargs)


async def test_agent_prompt_blocks_and_block_details(prompt_api_harness):
    resp = await _request("GET", f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/blocks")
    assert resp.status_code == 200

    data = resp.json()
    assert data["static_block_ids"] == ["role", "communication", "PromptAgent-custom"]
    assert data["dynamic_block_ids"] == ["catalog_context"]
    assert data["available_categories"] == ["capabilities", "context", "core"]
    assert [block["id"] for block in data["blocks"]] == [
        "role",
        "communication",
        "catalog_context",
        "optional_context",
        CUSTOM_INSTRUCTIONS_BLOCK_ID,
    ]
    assert data["blocks"][0]["name"] == "PromptAgent Role"

    detail = await _request("GET", f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/blocks/role")
    assert detail.status_code == 200
    assert detail.json()["content"] == "PromptAgent:role"
    assert detail.json()["block_type"] == "static"
    assert detail.json()["type"] == "static"

    missing = await _request(
        "GET",
        f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/blocks/{prompt_api_harness['missing_block_id']}",
    )
    assert missing.status_code == 404


async def test_agent_prompt_config_round_trip(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]
    user_id = canonical_test_user_id("auth0|prompt-test-user")

    default_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert default_resp.status_code == 200
    assert default_resp.json()["static_block_ids"] == ["role", "communication", "PromptAgent-custom"]
    assert default_resp.json()["dynamic_block_ids"] == ["catalog_context"]

    create_payload = {
        "static_block_ids": ["role", "communication"],
        "dynamic_block_ids": ["catalog_context"],
        "custom_instructions": "Agent save",
    }
    save_resp = await _request("PUT", f"/api/v1/agent/{agent_id}/prompts/config", json=create_payload)
    assert save_resp.status_code == 200
    saved = save_resp.json()
    assert saved["static_block_ids"] == ["role", "communication", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert saved["dynamic_block_ids"] == ["catalog_context"]
    assert saved["custom_instructions"] == "Agent save"
    assert saved["last_updated"] is not None

    stored = await prompt_config_service.get_effective_prompt_config(agent_id=agent_id, user_id=user_id)
    assert stored["custom_instructions"] == "Agent save"

    update_payload = {
        "static_block_ids": ["role"],
        "dynamic_block_ids": [],
        "custom_instructions": "Agent update",
    }
    update_resp = await _request("PUT", f"/api/v1/agent/{agent_id}/prompts/config", json=update_payload)
    assert update_resp.status_code == 200
    updated = update_resp.json()
    assert updated["static_block_ids"] == ["role", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert updated["dynamic_block_ids"] == []
    assert updated["custom_instructions"] == "Agent update"

    refreshed = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert refreshed.status_code == 200
    assert refreshed.json()["static_block_ids"] == ["role", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert refreshed.json()["dynamic_block_ids"] == []

    reset_resp = await _request("DELETE", f"/api/v1/agent/{agent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["static_block_ids"] == ["role", "communication", "PromptAgent-custom"]
    assert reset_resp.json()["dynamic_block_ids"] == ["catalog_context"]

    reset_config = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert reset_config.status_code == 200
    assert reset_config.json()["static_block_ids"] == ["role", "communication", "PromptAgent-custom"]
    assert reset_config.json()["dynamic_block_ids"] == ["catalog_context"]


async def test_agent_prompt_config_rejects_malformed_custom_instructions(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    response = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "static_block_ids": ["role"],
            "dynamic_block_ids": [],
            "custom_instructions": " Agent save ",
        },
    )

    assert response.status_code == 422


async def test_agent_prompt_defaults_honor_disabled_static_override(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    async def _load_prompt_block_overrides(_agent_name: str) -> dict[str, dict[str, Any]]:
        return {"role": {"type": "static", "enabled": False}}

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_block_overrides", _load_prompt_block_overrides)

    blocks_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/blocks")
    assert blocks_resp.status_code == 200
    blocks_data = blocks_resp.json()
    assert blocks_data["static_block_ids"] == ["communication", "PromptAgent-custom"]
    assert [block["id"] for block in blocks_data["blocks"]] == [
        "communication",
        "catalog_context",
        "optional_context",
        CUSTOM_INSTRUCTIONS_BLOCK_ID,
    ]

    config_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert config_resp.status_code == 200
    assert config_resp.json()["static_block_ids"] == ["communication", "PromptAgent-custom"]

    prompt_config_service._default_configs[agent_id] = {
        "static_block_ids": ["role", "communication"],
        "dynamic_block_ids": ["catalog_context"],
        "custom_instructions": None,
        "last_updated": "2026-04-10T12:00:00Z",
    }

    saved_config_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert saved_config_resp.status_code == 200
    assert saved_config_resp.json()["static_block_ids"] == ["communication"]
    assert saved_config_resp.json()["dynamic_block_ids"] == ["catalog_context"]

    prompt_config_service._default_configs[agent_id] = {
        "static_block_ids": ["communication"],
        "dynamic_block_ids": ["optional_context"],
        "custom_instructions": None,
        "last_updated": "2026-04-10T12:00:00Z",
    }

    dynamic_config_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert dynamic_config_resp.status_code == 200
    assert dynamic_config_resp.json()["dynamic_block_ids"] == ["optional_context"]


async def test_agent_prompt_config_rejects_malformed_block_ids(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    response = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "static_block_ids": [" role "],
            "dynamic_block_ids": ["catalog_context", "catalog_context"],
            "custom_instructions": "Agent save",
        },
    )

    assert response.status_code == 422


async def test_agent_prompt_preview_rejects_invalid_dynamic_block_ids(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    def _validate_prompt_configuration(_agent_name: str, blocks_config: dict[str, Any]) -> dict[str, Any]:
        if "missing_context" in blocks_config.get("dynamic_block_ids", []):
            return {"valid": False, "errors": ["Unknown dynamic prompt blocks: ['missing_context']"], "warnings": []}
        return {"valid": True, "errors": [], "warnings": []}

    monkeypatch.setattr(prompts_endpoints, "validate_prompt_configuration", _validate_prompt_configuration)

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/preview",
        json={
            "static_block_ids": ["role"],
            "dynamic_block_ids": ["missing_context"],
            "custom_instructions": "Preview instructions",
        },
    )

    assert response.status_code == 400
    assert "Unknown dynamic prompt blocks" in response.json()["detail"]
    assert captures["preview_calls"] == []


async def test_agent_prompt_config_uses_canonical_id_and_reset_returns_tenant_default(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]
    user_id = canonical_test_user_id("auth0|prompt-test-user")
    canonical_agent_id = "db-agent-primary"

    agent._db_agent_id = canonical_agent_id
    prompt_config_service._default_configs[canonical_agent_id] = {
        "static_block_ids": ["communication"],
        "dynamic_block_ids": [],
        "custom_instructions": "Tenant default",
        "last_updated": "2026-04-10T12:00:00Z",
    }

    save_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={"static_block_ids": ["role"], "dynamic_block_ids": [], "custom_instructions": "User override"},
    )
    assert save_resp.status_code == 200
    assert canonical_agent_id in prompt_config_service._configs[user_id]
    assert agent_id not in prompt_config_service._configs[user_id]

    get_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert get_resp.status_code == 200
    assert get_resp.json()["static_block_ids"] == ["role", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert get_resp.json()["dynamic_block_ids"] == []

    reset_resp = await _request("DELETE", f"/api/v1/agent/{agent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["static_block_ids"] == ["communication", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert reset_resp.json()["dynamic_block_ids"] == []
    assert reset_resp.json()["custom_instructions"] == "Tenant default"

    after_reset = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert after_reset.status_code == 200
    assert after_reset.json()["static_block_ids"] == ["communication", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert after_reset.json()["dynamic_block_ids"] == []


async def test_agent_prompt_preview_validate_and_analyze(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    monkeypatch.setattr(
        prompts_endpoints,
        "route_registered_prompt_blocks",
        lambda *_args, **_kwargs: RuntimePromptBlockGroups(
            system_blocks=[(5, "catalog_context", "<catalog_context>Catalog preview</catalog_context>")]
        ),
    )

    preview_payload = {
        "static_block_ids": ["communication", "role"],
        "dynamic_block_ids": ["catalog_context"],
        "custom_instructions": "Preview instructions",
    }
    preview_resp = await _request("POST", f"/api/v1/agent/{agent_id}/prompts/preview", json=preview_payload)
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["preview"] == "PromptAgent preview: communication | role"
    assert preview["full_prompt"] == (
        "PromptAgent full prompt: communication | role\n\n<catalog_context>Catalog preview</catalog_context>"
    )
    assert preview["blocks_used"] == ["communication", "role", "catalog_context"]
    assert preview["estimated_tokens"] == 321
    assert preview["dynamic_analysis"]["dynamic_sections"] == {"catalog_context": {"type": "dynamic"}}
    assert captures["preview_calls"][0]["static_block_ids"] == ["communication", "role"]
    assert captures["preview_calls"][0]["agent_name"] == "PromptAgent"

    validate_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/validate",
        json={"static_block_ids": ["role", "communication"], "dynamic_block_ids": ["catalog_context"]},
    )
    assert validate_resp.status_code == 200
    assert validate_resp.json()["valid"] is True
    assert validate_resp.json()["warnings"] == []

    invalid_validate = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/validate",
        json={"static_block_ids": [], "dynamic_block_ids": []},
    )
    assert invalid_validate.status_code == 200
    assert invalid_validate.json()["valid"] is True
    assert invalid_validate.json()["warnings"]

    # /analyze endpoint was removed — use /full-preview for token estimation


async def test_agent_prompt_preview_receives_static_overrides(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]
    override_rows = [
        {
            "name": "role",
            "type": "static",
            "enabled": True,
            "body": "Tenant role.",
            "content": "Tenant role.",
        }
    ]

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        include_disabled: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        return override_rows

    monkeypatch.setattr(prompts_endpoints, "load_db_prompt_blocks", _load_db_prompt_blocks)

    preview_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/preview",
        json={"static_block_ids": ["role"], "dynamic_block_ids": []},
    )

    assert preview_resp.status_code == 200
    assert captures["preview_calls"][-1]["prompt_block_overrides"] == {"role": override_rows[0]}


async def test_subagent_prompt_routes_and_missing_paths(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    subagent_id = prompt_api_harness["subagent_id"]

    sub_blocks = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks")
    assert sub_blocks.status_code == 200
    sub_blocks_data = sub_blocks.json()
    assert sub_blocks_data["static_block_ids"] == ["role", "communication", "PromptSubAgent-custom"]
    assert sub_blocks_data["dynamic_block_ids"] == ["catalog_context"]
    assert sub_blocks_data["blocks"][0]["name"] == "PromptSubAgent Role"

    sub_detail = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks/role")
    assert sub_detail.status_code == 200
    assert sub_detail.json()["name"] == "PromptSubAgent Role"

    sub_config = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config")
    assert sub_config.status_code == 200
    assert sub_config.json()["static_block_ids"] == ["role", "communication", "PromptSubAgent-custom"]
    assert sub_config.json()["dynamic_block_ids"] == ["catalog_context"]

    save_payload = {
        "static_block_ids": ["role"],
        "dynamic_block_ids": [],
        "custom_instructions": "Sub-agent save",
    }
    save_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=save_payload,
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["custom_instructions"] == "Sub-agent save"

    update_payload = {
        "static_block_ids": ["role", "communication"],
        "dynamic_block_ids": ["catalog_context"],
        "custom_instructions": "Sub-agent update",
    }
    update_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=update_payload,
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["static_block_ids"] == ["role", "communication", CUSTOM_INSTRUCTIONS_BLOCK_ID]
    assert update_resp.json()["dynamic_block_ids"] == ["catalog_context"]

    monkeypatch.setattr(
        prompts_endpoints,
        "route_registered_prompt_blocks",
        lambda *_args, **_kwargs: RuntimePromptBlockGroups(
            system_blocks=[(5, "catalog_context", "<catalog_context>Sub-agent catalog preview</catalog_context>")]
        ),
    )
    preview_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/preview",
        json={"static_block_ids": ["role"], "dynamic_block_ids": ["catalog_context"]},
    )
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["preview"].startswith("PromptSubAgent preview:")
    assert preview["full_prompt"] == (
        "PromptSubAgent full prompt: role\n\n<catalog_context>Sub-agent catalog preview</catalog_context>"
    )
    assert preview["dynamic_analysis"]["dynamic_sections"] == {"catalog_context": {"type": "dynamic"}}

    reset_resp = await _request("DELETE", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["static_block_ids"] == ["role", "communication", "PromptSubAgent-custom"]
    assert reset_resp.json()["dynamic_block_ids"] == ["catalog_context"]

    missing_subagent = await _request(
        "GET",
        f"/api/v1/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/blocks",
    )
    assert missing_subagent.status_code == 404

    missing_subagent_detail = await _request(
        "GET",
        f"/api/v1/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/blocks/role",
    )
    assert missing_subagent_detail.status_code == 404

    missing_subagent_config = await _request(
        "GET",
        f"/api/v1/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/config",
    )
    assert missing_subagent_config.status_code == 404


async def test_full_prompt_preview_is_deterministic(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    captures = prompt_api_harness["captures"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    await prompt_config_service.upsert_user_prompt_config(
        agent_id=agent_id,
        user_id=canonical_test_user_id("auth0|prompt-test-user"),
        static_block_ids=["role"],
        dynamic_block_ids=[],
        custom_instructions="Saved instructions",
    )

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "attachment_ids": ["file-1"],
            "knowledge_bases": ["kb-1"],
        },
    )
    assert resp.status_code == 200

    data = resp.json()
    assert data["tokens_estimated"] == 321
    assert "PromptAgent base prompt" in data["system_prompt"]
    assert "voice=default" in data["system_prompt"]
    assert "style=default" in data["system_prompt"]
    assert "verbosity=medium" in data["system_prompt"]
    assert "user=Prompt Tester" in data["system_prompt"]
    assert f"blocks=role,{CUSTOM_INSTRUCTIONS_BLOCK_ID}" in data["system_prompt"]
    assert len(data["messages"]) == 8
    assert data["messages"][-1]["role"] == "user"
    assert "Hello there [kb=1] [files=1] [entities=0]" in data["messages"][-1]["content"]
    assert "<system_context>" in data["messages"][-1]["content"]

    assert captures["attachment_calls"][0] == {"file_id": "file-1", "tenant": "test-tenant"}
    assert captures["kb_calls"][0]["kb_ids"] == ["kb-1"]
    assert captures["vision_calls"][0]["text"] == "Hello there [kb=1] [files=1] [entities=0]"
    assert captures["context_calls"][0]["message"] == "Hello there"
    first_request = agent.system_message_requests[0]
    assert first_request.user_name == "Prompt Tester"
    assert first_request.personalization is None
    assert first_request.prompt_configs[agent_id]["static_block_ids"] == [
        "role",
        CUSTOM_INSTRUCTIONS_BLOCK_ID,
    ]
    assert first_request.prompt_configs[agent_id]["dynamic_block_ids"] == []
    assert first_request.context_snapshots == {
        agent_id: {"context": "snapshot"},
        agent.name: {"context": "snapshot"},
    }
    # No memory policy on the request → the recall coroutine is never created.
    prompt_api_harness["recall_archival"].assert_not_awaited()
    prompt_api_harness["recall_conversations"].assert_not_awaited()
    assert "<archival_memory>" not in data["messages"][-1]["content"]


async def test_full_prompt_preview_loads_configs_before_pre_gather_tasks(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    attachment_mock = AsyncMock(return_value=[])

    async def _failing_load_prompt_configs(_user_id: str) -> dict[str, dict[str, Any]]:
        raise RuntimeError("prompt configs unavailable")

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _failing_load_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "gather_authorized_attachment_contents", attachment_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "attachment_ids": ["file-1"],
            "knowledge_bases": ["kb-1"],
        },
    )

    assert resp.status_code == 500
    attachment_mock.assert_not_awaited()
    prompt_api_harness["recall_archival"].assert_not_awaited()
    prompt_api_harness["recall_conversations"].assert_not_awaited()


async def test_full_prompt_preview_image_attachment_overrides_text_only_model(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    async def _gather_image_attachment(
        attachment_ids: list[str] | None,
        _current_user: AuthenticatedPrincipal,
    ) -> list[dict[str, Any]]:
        return [
            {
                "metadata": {
                    "file_type": ".PNG",
                    "file_name": f"{attachment_ids[0]}.png",
                },
                "content": "image-bytes",
            }
        ]

    monkeypatch.setattr(prompts_endpoints, "gather_authorized_attachment_contents", _gather_image_attachment)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Describe this",
            "attachment_ids": ["image-1"],
            "model": "xai/grok-4.20",
        },
    )

    assert resp.status_code == 200
    assert captures["vision_calls"][-1]["has_images"] is True
    assert captures["vision_calls"][-1]["model"] == "vision-model"


async def test_full_prompt_preview_routes_registered_dynamic_context_blocks(prompt_api_harness, monkeypatch):
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry

    agent_id = prompt_api_harness["agent_id"]
    snapshot = dict(prompt_block_registry._blocks)
    try:
        prompt_block_registry._blocks = {}
        prompt_block_registry._register(
            PromptBlockRegistration(name="stable_context", agents=["PromptAgent"], scope="conversation", order=10)
        )
        prompt_block_registry._register(
            PromptBlockRegistration(name="turn_context", agents=["PromptAgent"], scope="turn", order=20)
        )
        prompt_block_registry._register(
            PromptBlockRegistration(
                name="turn_reminder",
                agents=["PromptAgent"],
                scope="turn",
                tags=["reminder"],
                order=30,
            )
        )

        async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
            return (
                {
                    "stable_context": "<stable_context>stable preview</stable_context>",
                    "turn_context": "<turn_context>turn preview</turn_context>",
                    "turn_reminder": "<turn_reminder>remember preview</turn_reminder>",
                },
                [],
            )

        monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

        resp = await _request(
            "POST",
            f"/api/v1/agent/{agent_id}/prompts/full-preview",
            json={"message": "Hello there"},
        )
    finally:
        prompt_block_registry._blocks = snapshot

    assert resp.status_code == 200
    data = resp.json()
    assert "<stable_context>stable preview</stable_context>" in data["system_prompt"]
    user_content = data["messages"][-1]["content"]
    assert "<turn_context>turn preview</turn_context>" in user_content
    assert "<turn_reminder>remember preview</turn_reminder>" in user_content


async def test_full_prompt_preview_binds_catalog_scoping_before_dynamic_blocks(prompt_api_harness, monkeypatch):
    from framework.context.tool_context import get_artifacts, get_knowledge_bases, get_skills

    agent_id = prompt_api_harness["agent_id"]
    observed: dict[str, Any] = {}

    async def _resolve_requested_agent_knowledge_base_scope(
        *,
        agent_db_id: str | None,
        agent_name: str,
        requested_kb_ids: list[str] | None,
        current_user: AuthenticatedPrincipal,
    ) -> list[str] | None:
        return ["kb-allowed"]

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        observed["skills"] = get_skills()
        observed["artifacts"] = get_artifacts()
        observed["knowledge_bases"] = get_knowledge_bases()
        return {}, []

    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_requested_agent_knowledge_base_scope",
        _resolve_requested_agent_knowledge_base_scope,
    )
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "knowledge_bases": ["kb-requested"],
            "skills": ["skill-1"],
            "artifacts": ["artifact-1"],
        },
    )

    assert resp.status_code == 200
    assert observed == {
        "skills": ["skill-1"],
        "artifacts": ["artifact-1"],
        "knowledge_bases": ["kb-allowed"],
    }


async def test_full_prompt_preview_empty_catalog_scopes_are_authoritative(prompt_api_harness, monkeypatch):
    from framework.context.tool_context import (
        get_artifacts,
        get_knowledge_bases,
        get_skills,
        set_artifacts,
        set_knowledge_bases,
        set_skills,
    )

    agent_id = prompt_api_harness["agent_id"]
    observed: dict[str, Any] = {}

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        observed["skills"] = get_skills()
        observed["artifacts"] = get_artifacts()
        observed["knowledge_bases"] = get_knowledge_bases()
        return {}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    set_skills(["stale-skill"])
    set_artifacts(["stale-artifact"])
    set_knowledge_bases(["stale-kb"])

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "knowledge_bases": [],
            "skills": [],
            "artifacts": [],
        },
    )

    assert resp.status_code == 200
    assert observed == {"skills": [], "artifacts": [], "knowledge_bases": []}


async def test_full_prompt_preview_token_count_runs_off_event_loop(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    event_loop_thread = threading.get_ident()
    counter_thread: int | None = None

    def token_counter(**_kwargs):
        nonlocal counter_thread
        counter_thread = threading.get_ident()
        return 654

    monkeypatch.setattr(prompts_endpoints.litellm, "token_counter", token_counter)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"message": "Hello there"},
    )

    assert resp.status_code == 200
    assert resp.json()["tokens_estimated"] == 654
    assert counter_thread is not None
    assert counter_thread != event_loop_thread


async def test_full_prompt_preview_rebuilds_context_when_warm_snapshot_is_empty(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[None, list[Any]]:
        return None, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"message": "Hello there"},
    )

    assert resp.status_code == 200
    assert agent.system_message_requests[0].context_snapshots == {
        agent_id: None,
        agent.name: None,
    }


async def test_full_prompt_preview_uses_agent_scoped_kbs(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    async def _resolve_requested_agent_knowledge_base_scope(
        *,
        agent_db_id: str | None,
        agent_name: str,
        requested_kb_ids: list[str] | None,
        current_user: AuthenticatedPrincipal,
    ) -> list[str] | None:
        assert agent_db_id == agent_id
        assert agent_name == "PromptAgent"
        assert current_user.tenant_name == "test-tenant"
        return ["kb-1", "kb-3"]

    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_requested_agent_knowledge_base_scope",
        _resolve_requested_agent_knowledge_base_scope,
    )

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "knowledge_bases": ["kb-1", "kb-2", "kb-3"],
        },
    )

    assert resp.status_code == 200
    assert captures["kb_calls"][0]["kb_ids"] == ["kb-1", "kb-3"]


async def test_full_prompt_preview_auto_memory_policy_injects_archival_memory(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    recall_archival = prompt_api_harness["recall_archival"]
    recall_archival.return_value = ["Acme renewal: CFO wants options by May 12."]

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "What should I remember about Acme?",
            "memory_policy": {
                "archival_auto_recall": True,
                "archival_limit": 3,
                "min_score": 0.5,
            },
        },
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<system_reminders>" in user_content
    assert "<archival_memory>" in user_content
    assert "Acme renewal: CFO wants options by May 12." in user_content
    assert "<past_conversations>" not in user_content
    recall_archival.assert_awaited_once()
    recall_kwargs = recall_archival.await_args.kwargs
    assert recall_kwargs["user_id"] == canonical_test_user_id("auth0|prompt-test-user")
    assert recall_kwargs["message"] == "What should I remember about Acme?"
    assert recall_kwargs["agent_id"] == agent_id
    assert recall_kwargs["timeout_sec"] == prompts_endpoints._PREVIEW_ARCHIVAL_RECALL_TIMEOUT
    assert recall_kwargs["label"] == "prompt_preview archival_recall"
    assert recall_kwargs["memory_policy"].archival_auto_recall is True
    assert recall_kwargs["memory_policy"].archival_limit == 3
    assert recall_kwargs["memory_policy"].min_score == 0.5
    assert agent.system_message_requests[0].memory_policy["archival_auto_recall"] is True


async def test_full_prompt_preview_skips_conversation_recall_by_default(prompt_api_harness):
    """No memory policy on the request → preview schedules neither recall coroutine."""
    agent_id = prompt_api_harness["agent_id"]
    recall_conversations = prompt_api_harness["recall_conversations"]
    recall_archival = prompt_api_harness["recall_archival"]

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"message": "Hello there"},
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<past_conversations>" not in user_content
    assert "<archival_memory>" not in user_content
    # Opt-in is off (no policy), so neither recall coroutine is created — zero work.
    recall_conversations.assert_not_awaited()
    recall_archival.assert_not_awaited()


async def test_full_prompt_preview_skips_recall_when_flags_off(prompt_api_harness):
    """An explicit memory policy with both flags ``False`` still schedules no recall."""
    agent_id = prompt_api_harness["agent_id"]
    recall_conversations = prompt_api_harness["recall_conversations"]
    recall_archival = prompt_api_harness["recall_archival"]

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "memory_policy": {
                "archival_auto_recall": False,
                "conversation_auto_recall": False,
            },
        },
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<past_conversations>" not in user_content
    assert "<archival_memory>" not in user_content
    recall_conversations.assert_not_awaited()
    recall_archival.assert_not_awaited()


async def test_full_prompt_preview_auto_memory_policy_injects_past_conversations(prompt_api_harness, monkeypatch):
    """With ``conversation_auto_recall=True`` + matches present, the preview surfaces a ``<past_conversations>`` block.

    The match list is opaque to the recall function (mocked here); the renderer
    converts it into a rendered string. We mock the renderer to assert the
    block body wiring without depending on FTS / history rebuild internals.
    """
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    recall_conversations = prompt_api_harness["recall_conversations"]
    match_sentinel = object()
    recall_conversations.return_value = [match_sentinel]

    rendered_body = (
        '[Conversation] title="Renewal chat" id="conv_abc" created_at="" updated_at=""\n'
        "[seq:11 | User] When does Acme renewal close?\n"
        "[seq:12 | Assistant] It closes Q3 this year."
    )
    render_mock = AsyncMock(return_value=rendered_body)
    monkeypatch.setattr(prompts_endpoints, "format_conversation_recall_best_effort", render_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Remind me about Acme renewal",
            "memory_policy": {
                "conversation_auto_recall": True,
                "conversation_limit": 2,
                "conversation_max_chars": 1500,
                "min_score": 0.10,
            },
        },
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<system_reminders>" in user_content
    assert "<past_conversations>" in user_content
    assert "[seq:11 | User] When does Acme renewal close?" in user_content
    assert "<archival_memory>" not in user_content
    recall_conversations.assert_awaited_once()
    kwargs = recall_conversations.await_args.kwargs
    assert kwargs["user_id"] == canonical_test_user_id("auth0|prompt-test-user")
    assert kwargs["agent_id"] == agent_id
    assert kwargs["query"] == "Remind me about Acme renewal"
    assert kwargs["label"] == "prompt_preview conversation_recall"
    assert kwargs["memory_policy"].conversation_auto_recall is True
    render_mock.assert_awaited_once()
    render_kwargs = render_mock.await_args.kwargs
    assert render_kwargs["max_total_chars"] == 1500
    assert render_kwargs["max_matches"] == 2
    assert agent.system_message_requests[0].memory_policy["conversation_auto_recall"] is True


async def test_full_prompt_preview_injects_both_archival_and_past_conversations(prompt_api_harness, monkeypatch):
    """Both flags on with matches in both stores → both named blocks appear."""
    agent_id = prompt_api_harness["agent_id"]
    recall_archival = prompt_api_harness["recall_archival"]
    recall_archival.return_value = ["Acme renewal closes 2026-09-30."]
    recall_conversations = prompt_api_harness["recall_conversations"]
    recall_conversations.return_value = [object()]

    rendered_body = (
        '[Conversation] title="Renewal chat" id="conv_xyz" created_at="" updated_at=""\n'
        "[seq:5 | User] What's the latest on Acme?"
    )
    render_mock = AsyncMock(return_value=rendered_body)
    monkeypatch.setattr(prompts_endpoints, "format_conversation_recall_best_effort", render_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Latest on Acme renewal?",
            "memory_policy": {
                "archival_auto_recall": True,
                "conversation_auto_recall": True,
                "min_score": 0.08,
            },
        },
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<archival_memory>" in user_content
    assert "Acme renewal closes 2026-09-30." in user_content
    assert "<past_conversations>" in user_content
    assert "What's the latest on Acme?" in user_content
    # Token-saving invariant: when matches exist in both stores, both blocks
    # appear. Conversely, when both return None (covered by the default test
    # above), no reminder block leaks.


async def test_full_prompt_preview_skips_blocks_when_both_flags_on_but_no_matches(
    prompt_api_harness,
):
    """Both flags on but neither store yields matches → no reminder, no token cost."""
    agent_id = prompt_api_harness["agent_id"]
    prompt_api_harness["recall_archival"].return_value = None
    prompt_api_harness["recall_conversations"].return_value = None

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Anything about Acme?",
            "memory_policy": {
                "archival_auto_recall": True,
                "conversation_auto_recall": True,
            },
        },
    )

    assert resp.status_code == 200
    user_content = resp.json()["messages"][-1]["content"]
    assert "<archival_memory>" not in user_content
    assert "<past_conversations>" not in user_content
    # No <system_reminders> envelope should land when both stores are empty
    # — the only remaining reminder sources are runtime prompt blocks, which
    # this harness leaves untouched, so an empty list yields no envelope.
    assert "<system_reminders>" not in user_content
