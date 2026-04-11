#!/usr/bin/env python3
"""Deterministic ASGI coverage for prompt configuration endpoints."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.asgi import app
from app.endpoints import prompts as prompts_endpoints
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.configuration import normalize_prompt_block_ids, normalize_prompt_custom_instructions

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
        self._db_agent_id: str | None = None
        self.sub_agents: dict[str, FakeAgent] = {}
        self.system_message_requests: list[dict[str, Any]] = []

    def _build_system_messages(self, request_context: dict[str, Any]) -> list[dict[str, str]]:
        self.system_message_requests.append(deepcopy(request_context))
        personalization = request_context.get("personalization", {})
        prompt_config = request_context.get("prompt_configs", {}).get(self._db_agent_id or "", {})
        configured_blocks = prompt_config.get("block_ids", [])
        return [
            {"role": "system", "content": f"{self.name} base prompt"},
            {"role": "system", "content": f"tone={personalization.get('baseStyleTone', 'default')}"},
            {"role": "system", "content": f"user={request_context.get('user_name', '')}"},
            {"role": "system", "content": f"blocks={','.join(configured_blocks)}"},
        ]

    def _inject_system_reminders_into_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        request_context: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not messages or request_context is None:
            return messages
        updated = list(messages)
        for index in range(len(updated) - 1, -1, -1):
            if updated[index].get("role") == "user":
                user_message = dict(updated[index])
                content = str(user_message.get("content", "")).rstrip()
                reminder = "<system_reminders>\npreview-datetime\n</system_reminders>"
                user_message["content"] = f"{content}\n\n{reminder}" if content else reminder
                updated[index] = user_message
                break
        return updated


class FakePromptBuilder:
    last_instance: FakePromptBuilder | None = None

    def __init__(self, agent_name: str):
        self.agent_name = agent_name
        self.blocks = {
            "role": SimpleNamespace(enabled=True),
            "communication": SimpleNamespace(enabled=True),
        }
        self.custom_instructions: str | None = None
        self.build_called = False
        FakePromptBuilder.last_instance = self

    def set_enabled_blocks(self, block_ids: list[str]) -> None:
        selected = set(normalize_prompt_block_ids(block_ids))
        for block_id in self.blocks:
            self.blocks[block_id].enabled = block_id in selected

    def build(self) -> SimpleNamespace:
        self.build_called = True
        enabled_blocks = [block_id for block_id, block in self.blocks.items() if block.enabled]
        return SimpleNamespace(
            token_count=77,
            metadata={"build_timestamp": "2026-04-10T12:00:00Z"},
            blocks_used=enabled_blocks,
        )


class InMemorySettingsService:
    def __init__(self) -> None:
        self._settings: dict[str, dict[str, Any]] = {}
        self.update_calls: list[tuple[str, dict[str, Any]]] = []

    def _default_settings(self) -> dict[str, Any]:
        return {
            "personalization": {
                "baseStyleTone": "warm",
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

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        user_config = self._configs.get(user_id, {}).get(agent_id)
        if user_config is not None:
            return deepcopy(user_config)
        default_config = self._default_configs.get(agent_id)
        return deepcopy(default_config) if default_config is not None else None

    async def list_effective_prompt_configs(self, *, user_id: str) -> dict[str, dict[str, Any]]:
        resolved = deepcopy(self._default_configs)
        resolved.update(deepcopy(self._configs.get(user_id, {})))
        return resolved

    async def upsert_user_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str,
        block_ids: list[str],
        custom_instructions: str | None,
    ) -> SimpleNamespace:
        user_configs = self._configs.setdefault(user_id, {})
        normalized_block_ids = normalize_prompt_block_ids(block_ids)
        normalized_custom_instructions = normalize_prompt_custom_instructions(custom_instructions)
        config = {
            "block_ids": normalized_block_ids,
            "custom_instructions": normalized_custom_instructions,
            "last_updated": "2026-04-10T12:00:00Z",
        }
        user_configs[agent_id] = config
        return SimpleNamespace(
            block_ids=normalized_block_ids,
            custom_instructions=normalized_custom_instructions,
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

    async def _current_user() -> Auth0User:
        return Auth0User(
            auth0_user_id="auth0|prompt-test-user",
            email="prompt.tester@example.com",
            tenant_name="test-tenant",
            name="Prompt Tester",
        )

    async def _get_agent_by_id(agent_id: str) -> FakeAgent:
        if agent_id == PRIMARY_AGENT_ID:
            return primary_agent
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")

    async def _get_sub_agent_by_id(agent: FakeAgent, subagent_id: str) -> FakeAgent | None:
        return agent.sub_agents.get(subagent_id)

    async def _get_settings_service() -> InMemorySettingsService:
        return settings_service

    async def _get_prompt_config_service() -> InMemoryPromptConfigService:
        return prompt_config_service

    def _list_prompt_blocks(agent_name: str) -> list[FakePromptBlock]:
        return [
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
                "dynamic",
                description="Communication block",
                generator_function="build_communication_block",
            ),
        ]

    def _get_agent_defaults(agent_name: str) -> dict[str, Any]:
        return {
            "agent_name": agent_name,
            "all_blocks": ["role", "communication", f"{agent_name}-custom"],
            "available_agents": ["PromptAgent", "PromptSubAgent"],
        }

    def _validate_prompt_configuration(agent_name: str, blocks_config: dict[str, Any]) -> dict[str, Any]:
        block_ids = list(blocks_config.get("block_ids", []))
        if not block_ids:
            return {"valid": False, "errors": ["No blocks selected"], "warnings": []}

        warnings = []
        if "role" not in block_ids:
            warnings.append("Missing recommended core blocks: ['role']")
        if "communication" not in block_ids:
            warnings.append("Missing recommended core blocks: ['communication']")

        return {
            "valid": True,
            "errors": [],
            "warnings": warnings,
            "agent_name": agent_name,
        }

    def _build_prompt_preview(
        agent_name: str,
        block_ids: list[str],
        custom_instructions: str | None = None,
        agent_instance: Any | None = None,
    ) -> dict[str, Any]:
        blocks_used = list(block_ids)
        captures["preview_calls"].append(
            {
                "agent_name": agent_name,
                "block_ids": list(block_ids),
                "custom_instructions": custom_instructions,
                "agent_instance": agent_instance,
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
                "dynamic_sections": {bid: {"type": "dynamic"} for bid in blocks_used if bid == "communication"},
                "static_sections": {bid: {"type": "static"} for bid in blocks_used if bid != "communication"},
                "summary": {
                    "total_dynamic_sections": sum(1 for bid in blocks_used if bid == "communication"),
                    "total_static_sections": sum(1 for bid in blocks_used if bid != "communication"),
                },
            },
        }

    def _get_block_details(block_id: str, agent_name: str = "default") -> dict[str, Any] | None:
        captures["block_details_calls"].append({"agent_name": agent_name, "block_id": block_id})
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

    async def _gather_attachment_contents(attachment_ids: list[str] | None) -> list[dict[str, Any]]:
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

    def _format_message_with_attachments(
        *,
        message: str,
        file_contents: list[dict[str, Any]],
        model_override: str | None,
        image_detail: str | None,
        has_images: bool,
    ) -> tuple[str, list[dict[str, Any]] | None]:
        captures["vision_calls"].append(
            {
                "text": message,
                "file_contents": file_contents,
                "has_vision_model": bool(model_override),
                "image_detail": image_detail,
                "has_images": has_images,
            }
        )
        return f"{message} [attachments={len(file_contents)}]", None

    async def _search_knowledge_bases_by_ids(
        query: str,
        kb_ids: list[str],
        limit: int,
        search_type: str,
        similarity_threshold: float,
        enable_query_rewrite: bool = False,
    ) -> dict[str, Any]:
        captures["kb_calls"].append(
            {
                "query": query,
                "kb_ids": list(kb_ids),
                "limit": limit,
                "search_type": search_type,
                "similarity_threshold": similarity_threshold,
                "enable_query_rewrite": enable_query_rewrite,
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
        current_user: Auth0User,
        user_settings: dict[str, Any],
        client_timezone: str | None,
        user_profile: dict[str, Any] | None = None,
        prompt_configs: dict[str, Any] | None = None,
        session_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_context: dict[str, Any] = {
            "user_name": current_user.name,
            "user_email": current_user.email,
            "user_company": current_user.tenant_name,
            "user_timezone": client_timezone,
        }
        personalization = user_settings.get("personalization", {})
        if isinstance(personalization, dict):
            request_context["personalization"] = {
                "baseStyleTone": personalization.get("baseStyleTone", "default"),
                "customInstructions": personalization.get("customInstructions", ""),
                "aboutUser": personalization.get("aboutUser", ""),
            }
        if prompt_configs:
            request_context["prompt_configs"] = prompt_configs
        if user_profile:
            request_context["user_title"] = user_profile.get("title")
        if session_context:
            request_context["session_context"] = session_context
        return request_context

    async def _resolve_entities(_context_refs: list[dict[str, str]] | None) -> list[dict[str, Any]]:
        return [{"id": "entity-1"}] if _context_refs else []

    async def _build_context_blocks(_agent_name: str, **_kwargs: Any) -> dict[str, str]:
        return {"context": "snapshot"}

    async def _fetch_user_profile() -> dict[str, Any]:
        return {"title": "Prompt Tester"}

    async def _load_user_settings(user_id: str) -> dict[str, Any]:
        return await settings_service.get_settings(user_id)

    def _set_request_tool_context(**_kwargs) -> None:
        return None

    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(prompts_endpoints, "get_sub_agent_by_id", _get_sub_agent_by_id)
    monkeypatch.setattr(prompts_endpoints, "get_prompt_config_service", _get_prompt_config_service)
    monkeypatch.setattr(prompts_endpoints, "list_prompt_blocks", _list_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "get_agent_defaults", _get_agent_defaults)
    monkeypatch.setattr(prompts_endpoints, "validate_prompt_configuration", _validate_prompt_configuration)
    monkeypatch.setattr(prompts_endpoints, "build_prompt_preview", _build_prompt_preview)
    monkeypatch.setattr(prompts_endpoints, "get_block_details", _get_block_details)
    monkeypatch.setattr(prompts_endpoints, "PromptBuilder", FakePromptBuilder)
    monkeypatch.setattr(prompts_endpoints, "gather_attachment_contents", _gather_attachment_contents)
    monkeypatch.setattr(prompts_endpoints, "format_message_with_attachments", _format_message_with_attachments)
    monkeypatch.setattr(prompts_endpoints, "search_knowledge_bases_by_ids", _search_knowledge_bases_by_ids)
    monkeypatch.setattr(prompts_endpoints, "build_llm_input_with_context_tags", _build_llm_input_with_context_tags)

    async def _load_prompt_configs(user_id: str) -> dict[str, dict[str, Any]]:
        return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)

    monkeypatch.setattr(prompts_endpoints, "_build_request_context", _build_request_context)
    monkeypatch.setattr(prompts_endpoints, "_fetch_user_profile", _fetch_user_profile)
    monkeypatch.setattr(prompts_endpoints, "_load_user_settings", _load_user_settings)
    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "_set_request_tool_context", _set_request_tool_context)
    monkeypatch.setattr(prompts_endpoints, "resolve_entities", _resolve_entities)
    monkeypatch.setattr(prompts_endpoints.global_prompt_block_registry, "build_blocks", _build_context_blocks)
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
        }
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override
        FakePromptBuilder.last_instance = None


async def _request(method: str, path: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("Authorization", "Bearer test-token")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kwargs)


async def test_agent_prompt_blocks_and_block_details(prompt_api_harness):
    resp = await _request("GET", f"/agent/{prompt_api_harness['agent_id']}/prompts/blocks")
    assert resp.status_code == 200

    data = resp.json()
    assert data["agent_defaults"] == ["role", "communication", "PromptAgent-custom"]
    assert data["available_categories"] == ["capabilities", "core"]
    assert [block["id"] for block in data["blocks"]] == ["role", "communication"]
    assert data["blocks"][0]["name"] == "PromptAgent Role"

    detail = await _request("GET", f"/agent/{prompt_api_harness['agent_id']}/prompts/blocks/role")
    assert detail.status_code == 200
    assert detail.json()["content"] == "PromptAgent:role"
    assert detail.json()["block_type"] == "static"
    assert detail.json()["type"] == "static"

    missing = await _request(
        "GET",
        f"/agent/{prompt_api_harness['agent_id']}/prompts/blocks/{prompt_api_harness['missing_block_id']}",
    )
    assert missing.status_code == 404


async def test_agent_prompt_config_round_trip(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]
    user_id = "auth0|prompt-test-user"

    default_resp = await _request("GET", f"/agent/{agent_id}/prompts/config")
    assert default_resp.status_code == 200
    assert default_resp.json()["block_ids"] == ["role", "communication", "PromptAgent-custom"]

    create_payload = {
        "block_ids": [" role ", "communication", "role", " "],
        "custom_instructions": "  Agent save  ",
    }
    save_resp = await _request("POST", f"/agent/{agent_id}/prompts/config", json=create_payload)
    assert save_resp.status_code == 200
    saved = save_resp.json()
    assert saved["block_ids"] == ["role", "communication"]
    assert saved["custom_instructions"] == "Agent save"
    assert saved["last_updated"] is not None

    stored = await prompt_config_service.get_effective_prompt_config(agent_id=agent_id, user_id=user_id)
    assert stored["custom_instructions"] == "Agent save"

    update_payload = {
        "block_ids": ["role"],
        "custom_instructions": "Agent update",
    }
    update_resp = await _request("PUT", f"/agent/{agent_id}/prompts/config", json=update_payload)
    assert update_resp.status_code == 200
    updated = update_resp.json()
    assert updated["block_ids"] == ["role"]
    assert updated["custom_instructions"] == "Agent update"

    refreshed = await _request("GET", f"/agent/{agent_id}/prompts/config")
    assert refreshed.status_code == 200
    assert refreshed.json()["block_ids"] == ["role"]

    reset_resp = await _request("DELETE", f"/agent/{agent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["block_ids"] == ["role", "communication", "PromptAgent-custom"]

    reset_config = await _request("GET", f"/agent/{agent_id}/prompts/config")
    assert reset_config.status_code == 200
    assert reset_config.json()["block_ids"] == ["role", "communication", "PromptAgent-custom"]


async def test_agent_prompt_config_uses_canonical_id_and_reset_returns_tenant_default(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]
    user_id = "auth0|prompt-test-user"
    canonical_agent_id = "db-agent-primary"

    agent._db_agent_id = canonical_agent_id
    prompt_config_service._default_configs[canonical_agent_id] = {
        "block_ids": ["communication"],
        "custom_instructions": "Tenant default",
        "last_updated": "2026-04-10T12:00:00Z",
    }

    save_resp = await _request(
        "POST",
        f"/agent/{agent_id}/prompts/config",
        json={"block_ids": ["role"], "custom_instructions": "User override"},
    )
    assert save_resp.status_code == 200
    assert canonical_agent_id in prompt_config_service._configs[user_id]
    assert agent_id not in prompt_config_service._configs[user_id]

    get_resp = await _request("GET", f"/agent/{agent_id}/prompts/config")
    assert get_resp.status_code == 200
    assert get_resp.json()["block_ids"] == ["role"]

    reset_resp = await _request("DELETE", f"/agent/{agent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["block_ids"] == ["communication"]
    assert reset_resp.json()["custom_instructions"] == "Tenant default"

    after_reset = await _request("GET", f"/agent/{agent_id}/prompts/config")
    assert after_reset.status_code == 200
    assert after_reset.json()["block_ids"] == ["communication"]


async def test_agent_prompt_preview_validate_and_analyze(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    preview_payload = {
        "block_ids": ["communication", "role"],
        "custom_instructions": "Preview instructions",
    }
    preview_resp = await _request("POST", f"/agent/{agent_id}/prompts/preview", json=preview_payload)
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["preview"] == "PromptAgent preview: communication | role"
    assert preview["blocks_used"] == ["communication", "role"]
    assert preview["estimated_tokens"] == 123
    assert captures["preview_calls"][0]["block_ids"] == ["communication", "role"]
    assert captures["preview_calls"][0]["agent_name"] == "PromptAgent"

    validate_resp = await _request(
        "POST",
        f"/agent/{agent_id}/prompts/validate",
        json={"block_ids": ["role", "communication"]},
    )
    assert validate_resp.status_code == 200
    assert validate_resp.json()["valid"] is True
    assert validate_resp.json()["warnings"] == []

    invalid_validate = await _request(
        "POST",
        f"/agent/{agent_id}/prompts/validate",
        json={"block_ids": []},
    )
    assert invalid_validate.status_code == 200
    assert invalid_validate.json()["valid"] is False
    assert invalid_validate.json()["errors"] == ["No blocks selected"]

    analyze_payload = {
        "block_ids": ["communication", "role"],
        "custom_instructions": "Analyze instructions",
    }
    analyze_resp = await _request("POST", f"/agent/{agent_id}/prompts/analyze", json=analyze_payload)
    assert analyze_resp.status_code == 200
    analyzed = analyze_resp.json()
    assert analyzed["agent_id"] == agent_id
    assert analyzed["configuration_summary"] == {
        "total_blocks": 2,
        "has_custom_instructions": True,
    }
    assert analyzed["estimated_tokens"] == 77
    assert analyzed["build_timestamp"] == "2026-04-10T12:00:00Z"

    builder = FakePromptBuilder.last_instance
    assert builder is not None
    assert builder.agent_name == "PromptAgent"
    assert builder.custom_instructions == "Analyze instructions"
    assert builder.blocks["role"].enabled is True
    assert builder.blocks["communication"].enabled is True
    assert builder.build_called is True


async def test_subagent_prompt_routes_and_missing_paths(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    subagent_id = prompt_api_harness["subagent_id"]

    sub_blocks = await _request("GET", f"/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks")
    assert sub_blocks.status_code == 200
    sub_blocks_data = sub_blocks.json()
    assert sub_blocks_data["agent_defaults"] == ["role", "communication", "PromptSubAgent-custom"]
    assert sub_blocks_data["blocks"][0]["name"] == "PromptSubAgent Role"

    sub_detail = await _request("GET", f"/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks/role")
    assert sub_detail.status_code == 200
    assert sub_detail.json()["name"] == "PromptSubAgent Role"

    sub_config = await _request("GET", f"/agent/{agent_id}/subagents/{subagent_id}/prompts/config")
    assert sub_config.status_code == 200
    assert sub_config.json()["block_ids"] == ["role", "communication", "PromptSubAgent-custom"]

    save_payload = {
        "block_ids": ["role"],
        "custom_instructions": "Sub-agent save",
    }
    save_resp = await _request(
        "POST",
        f"/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=save_payload,
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["custom_instructions"] == "Sub-agent save"

    update_payload = {
        "block_ids": ["role", "communication"],
        "custom_instructions": "Sub-agent update",
    }
    update_resp = await _request(
        "PUT",
        f"/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=update_payload,
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["block_ids"] == ["role", "communication"]

    preview_resp = await _request(
        "POST",
        f"/agent/{agent_id}/subagents/{subagent_id}/prompts/preview",
        json={"block_ids": ["role"]},
    )
    assert preview_resp.status_code == 200
    assert preview_resp.json()["preview"].startswith("PromptSubAgent preview:")

    reset_resp = await _request("DELETE", f"/agent/{agent_id}/subagents/{subagent_id}/prompts/config")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["block_ids"] == ["role", "communication", "PromptSubAgent-custom"]

    missing_subagent = await _request(
        "GET",
        f"/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/blocks",
    )
    assert missing_subagent.status_code == 404

    missing_subagent_detail = await _request(
        "GET",
        f"/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/blocks/role",
    )
    assert missing_subagent_detail.status_code == 404

    missing_subagent_config = await _request(
        "GET",
        f"/agent/{agent_id}/subagents/{prompt_api_harness['missing_subagent_id']}/prompts/config",
    )
    assert missing_subagent_config.status_code == 404


async def test_full_prompt_preview_is_deterministic(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    captures = prompt_api_harness["captures"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    await prompt_config_service.upsert_user_prompt_config(
        agent_id=agent_id,
        user_id="auth0|prompt-test-user",
        block_ids=["role"],
        custom_instructions="Saved instructions",
    )

    resp = await _request(
        "POST",
        f"/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Hello there",
            "attachment_ids": ["file-1"],
            "knowledge_base_ids": ["kb-1"],
        },
    )
    assert resp.status_code == 200

    data = resp.json()
    assert data["tokens_estimated"] == 321
    assert "PromptAgent base prompt" in data["system_prompt"]
    assert "tone=warm" in data["system_prompt"]
    assert "user=Prompt Tester" in data["system_prompt"]
    assert "blocks=role" in data["system_prompt"]
    assert len(data["messages"]) == 5
    assert data["messages"][-1]["role"] == "user"
    assert "Hello there [attachments=1] [kb=1] [files=1] [entities=0]" in data["messages"][-1]["content"]
    assert "<system_reminders>" in data["messages"][-1]["content"]

    assert captures["attachment_calls"][0] == {"file_id": "file-1", "tenant": "test-tenant"}
    assert captures["kb_calls"][0]["kb_ids"] == ["kb-1"]
    assert captures["vision_calls"][0]["text"] == "Hello there"
    assert captures["context_calls"][0]["message"] == "Hello there [attachments=1]"
    assert agent.system_message_requests[0]["user_name"] == "Prompt Tester"
    assert agent.system_message_requests[0]["personalization"]["baseStyleTone"] == "warm"
    assert agent.system_message_requests[0]["prompt_configs"][agent_id]["block_ids"] == ["role"]
    assert agent.system_message_requests[0]["_context_snapshots"] == {"PromptAgent": {"context": "snapshot"}}
