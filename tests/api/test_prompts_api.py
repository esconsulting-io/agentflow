#!/usr/bin/env python3
"""Deterministic ASGI coverage for prompt configuration endpoints."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock
import uuid

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app import asgi
from app.asgi import app
from app.endpoints import prompts as prompts_endpoints
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.artifacts import Artifact
from framework.execution.runtime_context import RuntimeContext
from framework.extensions import RequestUserProfile
from framework.knowledge_bases import KnowledgeBase
from framework.memory.recall import ArchivalRecallMatch
from framework.models.agent_models import AgentConfig
from framework.models.memory_policy import MemoryPolicy
from framework.personalization import extract_personalization
from framework.prompts.catalog import PromptBlockCapabilities, PromptBlockCatalogItem
import framework.prompts.catalog_projection as catalog_projection
from framework.prompts.configuration import (
    validate_prompt_block_ids,
    validate_prompt_custom_instructions,
)
from framework.prompts.runtime_blocks import RuntimePromptBlockGroups, compose_user_content_with_runtime_context
from framework.services.agent_resource_dependencies import AgentResourceSelection
from framework.services.prompt_config_service import PromptConfigReadTimeout
from framework.services.settings_service import DEFAULT_SETTINGS, SettingsService
import framework.services.subagent_service as subagent_service
from framework.services.tool_service import ToolData
from framework.skills import Skill
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.api, pytest.mark.asyncio, pytest.mark.sub_agents]

TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"
TEST_IMAGE_ATTACHMENT_ID = "22222222-2222-4222-8222-222222222222"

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
        self.config = SimpleNamespace(memory_policy=MemoryPolicy())
        self._db_agent_id: str | None = None
        self.sub_agents: dict[str, FakeAgent] = {}
        self.system_message_requests: list[RuntimeContext] = []

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
        return set()

    def _build_system_messages(self, request_context: RuntimeContext) -> list[dict[str, str]]:
        self.system_message_requests.append(request_context.copy())
        personalization = request_context.personalization or {}
        prompt_config = request_context.prompt_configs.get(self._db_agent_id or "", {})
        configured_blocks = prompt_config.get("block_ids", [])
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
        return SettingsService._deep_merge(
            DEFAULT_SETTINGS,
            {
                "personalization": {
                    "voice": "friendly",
                    "style": "balanced",
                    "verbosity": "medium",
                    "customInstructions": "Prefer concise, structured answers.",
                    "aboutUser": "Prompt Tester",
                }
            },
        )

    async def get_settings(self, user_id: str) -> dict[str, Any]:
        settings = self._settings.setdefault(user_id, self._default_settings())
        return settings

    async def update_settings(self, user_id: str, payload: dict[str, Any]) -> None:
        current = await self.get_settings(user_id)
        self.update_calls.append((user_id, payload))
        for key, value in payload.items():
            current[key] = deepcopy(value)


class InMemoryPromptConfigService:
    def __init__(self) -> None:
        self._configs: dict[str, dict[str, dict[str, Any]]] = {}
        self._default_configs: dict[str, dict[str, Any]] = {}
        self.publish_calls: list[dict[str, Any]] = []

    def _runtime_config(self, config: dict[str, Any]) -> dict[str, Any]:
        return {
            "block_ids": validate_prompt_block_ids(config["block_ids"], field_name="block_ids"),
            "custom_instructions": None,
            "last_updated": config["updated_at"].isoformat(),
            "configuration_source": {
                "system_default": "system",
                "tenant_custom": "user",
                "user_override": "user",
            }[config["configuration_source"]],
            "revision": config["revision"],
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
        validate_prompt_custom_instructions(custom_instructions)
        ordered_block_ids = validate_prompt_block_ids([*static_block_ids, *dynamic_block_ids], field_name="block_ids")
        config = {
            "block_ids": ordered_block_ids,
            "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
            "revision": 1,
            "configuration_source": "user_override",
        }
        user_configs[agent_id] = config
        return SimpleNamespace(
            block_ids=ordered_block_ids,
            custom_instructions=None,
            configuration_source="user_override",
            revision=1,
            updated_at=datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
        )

    async def delete_user_prompt_config(self, *, agent_id: str, user_id: str) -> bool:
        user_configs = self._configs.setdefault(user_id, {})
        return user_configs.pop(agent_id, None) is not None

    async def get_tenant_prompt_config(self, *, agent_id: str) -> SimpleNamespace | None:
        config = self._default_configs.get(agent_id)
        return SimpleNamespace(**deepcopy(config)) if config is not None else None

    def to_runtime_config(self, row: SimpleNamespace | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = vars(row).copy()
        return self._runtime_config(data)

    async def preview_tenant_prompt_state(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: Any,
        block_ids: list[str],
        custom_instructions: str | None,
        block_mutations: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        del role
        if custom_instructions is not None:
            raise ValueError("custom_instructions is not supported by Prompt Builder")
        selected = list(validate_prompt_block_ids(block_ids, field_name="block_ids"))
        projected: list[dict[str, Any]] = []
        for mutation in block_mutations:
            if mutation["action"] == "update" and mutation.get("body") is not None:
                raise ValueError("fake prompt block updates are not supported")
            if mutation["action"] == "create":
                projected.append(
                    {
                        "id": f"draft:{mutation['block_id']}",
                        "name": mutation["block_id"],
                        "description": mutation["description"],
                        "message": mutation["message"],
                        "type": mutation["block_type"],
                        "mode": mutation["mode"],
                        "scope": mutation["scope"],
                        "tags": mutation["tags"],
                        "order": mutation.get("order"),
                        "ttl": None,
                        "agents": [],
                        "owner_agent_id": agent_id,
                        "enabled": mutation.get("enabled", True),
                        "revision": 1,
                        "created_by": None,
                        "created_at": "2026-04-10T12:00:00Z",
                        "updated_at": "2026-04-10T12:00:00Z",
                        "body": mutation["body"],
                        "content": mutation["body"],
                    }
                )
        return (
            {
                "block_ids": selected,
                "revision": 1,
                "configuration_source": "user",
                "last_updated": "2026-04-10T12:00:00Z",
                "custom_instructions": None,
            },
            projected,
        )

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: Any,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int,
        block_mutations: list[dict[str, Any]],
    ) -> SimpleNamespace:
        del actor_user_id, agent_name, role
        self.publish_calls.append(
            {
                "agent_id": agent_id,
                "expected_revision": expected_revision,
                "block_mutations": deepcopy(block_mutations),
            }
        )
        if custom_instructions is not None:
            raise ValueError("custom_instructions is not supported by Prompt Builder")
        selected = validate_prompt_block_ids(block_ids, field_name="block_ids")
        revision = (self._default_configs.get(agent_id) or {}).get("revision", 0) + 1
        config = {
            "block_ids": selected,
            "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
            "revision": revision,
            "configuration_source": "tenant_custom",
        }
        self._default_configs[agent_id] = config
        return SimpleNamespace(
            block_ids=selected,
            custom_instructions=None,
            configuration_source="tenant_custom",
            revision=revision,
            updated_at=datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
        )

    async def reset_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: Any,
        default_block_ids: list[str],
        snapshot_blocks: list[dict[str, Any]],
        actor_user_id: str,
        expected_revision: int,
    ) -> SimpleNamespace:
        del actor_user_id, agent_name, role, snapshot_blocks
        config = {
            "block_ids": list(default_block_ids),
            "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
            "revision": expected_revision + 1,
            "configuration_source": "system_default",
        }
        self._default_configs[agent_id] = config
        return SimpleNamespace(
            **config,
            custom_instructions=None,
        )


@pytest.fixture
def prompt_api_harness(monkeypatch):
    settings_service = InMemorySettingsService()
    prompt_config_service = InMemoryPromptConfigService()
    initial_config = {
        "block_ids": ["role", "communication", "catalog_context", "optional_context"],
        "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
        "revision": 1,
        "configuration_source": "system_default",
    }
    prompt_config_service._default_configs = {
        PRIMARY_AGENT_ID: deepcopy(initial_config),
        PRIMARY_SUBAGENT_ID: deepcopy(initial_config),
    }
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
            token_scopes=("agentflow:admin",),
        )

    async def _get_agent_by_id(agent_id: str) -> FakeAgent:
        if agent_id == PRIMARY_SUBAGENT_ID:
            return sub_agent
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
        ]
        if prompt_block_overrides and prompt_block_overrides.get("role", {}).get("enabled") is False:
            blocks = [block for block in blocks if block.dict()["id"] != "role"]
        return blocks

    def _get_agent_defaults(agent_name: str) -> dict[str, Any]:
        return {
            "agent_name": agent_name,
            "block_ids": ["role", "communication", "catalog_context"],
            "available_agents": ["PromptAgent", "PromptSubAgent"],
        }

    def _build_prompt_block_catalog(
        *,
        agent_name: str,
        role: Any = None,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
        db_prompt_blocks: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> list[PromptBlockCatalogItem]:
        del role
        specs = [
            ("role", "Role", "core", "static", "system", "conversation", 0),
            ("communication", "Communication", "capabilities", "static", "system", "conversation", 1),
            ("catalog_context", "Catalog Context", "context", "dynamic", "system", "conversation", 2),
            ("optional_context", "Optional Context", "context", "dynamic", "user", "turn", 3),
        ]
        if agent_name == "Research Partner":
            specs.extend(
                [
                    ("available_skills", "Available Skills", "context", "dynamic", "system", "conversation", 4),
                    (
                        "available_artifacts",
                        "Available Artifacts",
                        "context",
                        "dynamic",
                        "system",
                        "conversation",
                        5,
                    ),
                    (
                        "available_knowledge_bases",
                        "Available Knowledge Bases",
                        "context",
                        "dynamic",
                        "system",
                        "conversation",
                        6,
                    ),
                ]
            )
        rows_by_name = {str(row["name"]): row for row in db_prompt_blocks or []}
        rows_by_name.update(prompt_block_overrides or {})
        known_ids = {spec[0] for spec in specs}
        specs.extend(
            (
                block_id,
                block_id.replace("_", " ").title(),
                "custom",
                str(row["type"]),
                str(row["message"]),
                str(row["scope"]),
                int(row["order"]) if isinstance(row.get("order"), int) else 10_000,
            )
            for block_id, row in rows_by_name.items()
            if block_id not in known_ids
        )
        items: list[PromptBlockCatalogItem] = []
        for block_id, label, category, block_type, message, scope, order in specs:
            row = rows_by_name.get(block_id, {})
            enabled = bool(row.get("enabled", True))
            body = row.get("body", row.get("content"))
            if body is None and block_type == "static":
                body = f"{agent_name}:{block_id}"
            items.append(
                PromptBlockCatalogItem(
                    id=block_id,
                    label=f"{agent_name} {label}",
                    description=f"{label} block",
                    category=category,
                    block_type=block_type,
                    source_kind="literal" if block_type == "static" else "managed_runtime",
                    ownership="tenant" if row else "framework",
                    lane="agent_instructions" if message == "system" else "user_turn_context",
                    body=body,
                    message=message,
                    mode="cached",
                    scope=scope,
                    tags=[],
                    order=order,
                    ttl=None,
                    enabled=enabled,
                    revision=int(row["revision"]) if row.get("revision") is not None else None,
                    owner_agent_id=None,
                    has_shared_baseline=True,
                    slot_id=f"{message}:0",
                    slot_index=0,
                    used_inputs=[],
                    capabilities=PromptBlockCapabilities(
                        can_edit=block_type == "static",
                        can_remove=True,
                        can_reorder=True,
                        can_duplicate=block_type == "static",
                        can_change_placement=block_type == "static",
                    ),
                )
            )
        return items

    def _build_agent_prompt_block_catalog(
        *,
        agent_name: str,
        owner_agent_id: str | None,
        db_prompt_blocks: list[dict[str, Any]],
        role: Any = None,
    ) -> list[PromptBlockCatalogItem]:
        del owner_agent_id
        return prompts_endpoints.build_prompt_block_catalog(
            agent_name=agent_name,
            role=role,
            db_prompt_blocks=db_prompt_blocks,
        )

    def _get_default_prompt_config(catalog: list[PromptBlockCatalogItem], *, agent_name: str) -> dict[str, list[str]]:
        return {"block_ids": [item.id for item in catalog if item.enabled and item.capabilities.can_remove]}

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
        block_ids = list(blocks_config.get("block_ids", []))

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
        unavailable: list[dict[str, str]] | None = None,
        **_kwargs: Any,
    ) -> SimpleNamespace:
        captures["context_calls"].append(
            {
                "message": message,
                "kb_results": kb_results,
                "file_contents": file_contents,
                "entities": entities,
                "unavailable": unavailable,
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
        user_profile: RequestUserProfile | None = None,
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
            request_context.user_title = user_profile.title
        return request_context

    async def _resolve_entities(_context_refs: list[dict[str, str]] | None, *, db: Any) -> list[dict[str, Any]]:  # noqa: ARG001
        return [{"id": "entity-1"}] if _context_refs else []

    async def _build_registered_prompt_blocks(_agent_name: str, **kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {"context": "snapshot"}, list(kwargs.get("db_prompt_blocks") or [])

    def _route_configured_registered_prompt_blocks(
        context_blocks_snapshot: dict[str, str],
        *,
        prompt_config: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> RuntimePromptBlockGroups:
        selected = set(prompt_config.get("block_ids", [])) if prompt_config else set(context_blocks_snapshot)
        return RuntimePromptBlockGroups(
            system_blocks=[
                (index, name, content)
                for index, (name, content) in enumerate(context_blocks_snapshot.items())
                if name in selected
            ]
        )

    async def _fetch_user_profile() -> RequestUserProfile:
        return RequestUserProfile(title="Prompt Tester")

    async def _load_user_settings(user_id: str) -> dict[str, Any]:
        return await settings_service.get_settings(user_id)

    def _set_request_tool_context(**_kwargs) -> None:
        return None

    async def _load_prompt_block_overrides(
        _agent_name: str,
        _agent_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        return {}

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_disabled: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        del owner_agent_id, include_disabled, include_all_dynamic_overrides
        return []

    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(
        prompts_endpoints,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: nullcontext(object()))),
    )
    monkeypatch.setattr(prompts_endpoints, "require_sub_agent", _require_sub_agent)
    monkeypatch.setattr(
        subagent_service,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(return_value=None))),
    )
    monkeypatch.setattr(prompts_endpoints, "get_prompt_config_service", _get_prompt_config_service)
    monkeypatch.setattr(prompts_endpoints, "build_prompt_block_catalog", _build_prompt_block_catalog)
    monkeypatch.setattr(
        catalog_projection,
        "build_agent_prompt_block_catalog",
        _build_agent_prompt_block_catalog,
    )
    monkeypatch.setattr(prompts_endpoints, "_get_default_prompt_config", _get_default_prompt_config)
    monkeypatch.setattr(prompts_endpoints, "validate_prompt_configuration", _validate_prompt_configuration)
    monkeypatch.setattr(prompts_endpoints, "build_static_prompt_preview", _build_prompt_preview)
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
    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "set_resolved_request_tool_context", _set_request_tool_context)
    monkeypatch.setattr(prompts_endpoints, "resolve_entities", _resolve_entities)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "record_audit_event", AsyncMock())
    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_resource_selection_in_session",
        AsyncMock(side_effect=lambda _session, *, requested, **_kwargs: requested),
    )
    monkeypatch.setattr(prompts_endpoints.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_artifacts", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_knowledge_bases", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        prompts_endpoints,
        "route_configured_registered_prompt_blocks",
        _route_configured_registered_prompt_blocks,
    )
    recall_archival_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(prompts_endpoints, "auto_recall_archival_memory", recall_archival_mock)
    recall_conversations_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(prompts_endpoints, "auto_recall_conversations", recall_conversations_mock)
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
    assert data["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]
    assert data["available_categories"] == ["capabilities", "context", "core"]
    assert [block["id"] for block in data["blocks"]] == [
        "role",
        "communication",
        "catalog_context",
        "optional_context",
    ]
    assert data["blocks"][0]["label"] == "PromptAgent Role"

    detail = await _request("GET", f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/blocks/role")
    assert detail.status_code == 200
    assert detail.json()["body"] == "PromptAgent:role"
    assert detail.json()["block_type"] == "static"

    missing = await _request(
        "GET",
        f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/blocks/{prompt_api_harness['missing_block_id']}",
    )
    assert missing.status_code == 404


async def test_agent_prompt_config_round_trip(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    default_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert default_resp.status_code == 200
    assert default_resp.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]
    assert default_resp.json()["effective_block_ids"] == [
        "role",
        "communication",
        "catalog_context",
        "optional_context",
    ]

    create_payload = {
        "block_ids": ["role", "communication"],
        "expected_revision": default_resp.json()["revision"],
        "expected_catalog_revision": default_resp.json()["catalog_revision"],
    }
    save_resp = await _request("PUT", f"/api/v1/agent/{agent_id}/prompts/config", json=create_payload)
    assert save_resp.status_code == 200
    saved = save_resp.json()
    assert saved["block_ids"] == ["role", "communication"]
    assert saved["effective_block_ids"] == ["role", "communication"]
    assert saved["revision"] == 2

    update_payload = {
        "block_ids": ["role"],
        "expected_revision": saved["revision"],
        "expected_catalog_revision": saved["catalog_revision"],
    }
    update_resp = await _request("PUT", f"/api/v1/agent/{agent_id}/prompts/config", json=update_payload)
    assert update_resp.status_code == 200
    updated = update_resp.json()
    assert updated["block_ids"] == ["role"]
    assert updated["effective_block_ids"] == ["role"]

    refreshed = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert refreshed.status_code == 200
    assert refreshed.json()["block_ids"] == ["role"]
    assert refreshed.json()["effective_block_ids"] == ["role"]

    reset_resp = await _request(
        "DELETE",
        f"/api/v1/agent/{agent_id}/prompts/config?expected_revision={updated['revision']}",
    )
    assert reset_resp.status_code == 200, reset_resp.text
    assert reset_resp.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]

    reset_config = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert reset_config.status_code == 200
    assert reset_config.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]


async def test_agent_prompt_config_rejects_malformed_custom_instructions(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    response = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "block_ids": ["role"],
            "custom_instructions": " Agent save ",
            "expected_revision": 1,
            "expected_catalog_revision": "a" * 64,
        },
    )

    assert response.status_code == 422


async def test_agent_snapshot_ignores_later_disabled_static_override(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_disabled: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        del owner_agent_id, include_disabled, include_all_dynamic_overrides
        return [
            {
                "name": "role",
                "type": "static",
                "body": "",
                "enabled": False,
                "agents": [],
                "owner_agent_id": None,
            },
            {
                "name": "role",
                "type": "static",
                "body": "Creation-time role",
                "enabled": True,
                "agents": [],
                "owner_agent_id": agent_id,
                "revision": 1,
            },
        ]

    monkeypatch.setattr(prompts_endpoints, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", _load_db_prompt_blocks)

    blocks_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/blocks")
    assert blocks_resp.status_code == 200
    blocks_data = blocks_resp.json()
    assert blocks_data["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]
    assert [block["id"] for block in blocks_data["blocks"]] == [
        "role",
        "communication",
        "catalog_context",
        "optional_context",
    ]

    config_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert config_resp.status_code == 200
    assert config_resp.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]


async def test_agent_prompt_config_rejects_malformed_block_ids(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    response = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "block_ids": [" role ", "catalog_context", "catalog_context"],
            "expected_revision": 1,
            "expected_catalog_revision": "a" * 64,
        },
    )

    assert response.status_code == 422


async def test_agent_prompt_preview_rejects_invalid_dynamic_block_ids(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    def _validate_prompt_configuration(_agent_name: str, blocks_config: dict[str, Any]) -> dict[str, Any]:
        if "missing_context" in blocks_config.get("block_ids", []):
            return {"valid": False, "errors": ["Unknown dynamic prompt blocks: ['missing_context']"], "warnings": []}
        return {"valid": True, "errors": [], "warnings": []}

    monkeypatch.setattr(prompts_endpoints, "validate_prompt_configuration", _validate_prompt_configuration)

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/preview",
        json={
            "block_ids": ["role", "missing_context"],
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["message"] == "Invalid prompt composition"
    assert "missing_context" in response.json()["detail"]["error"]
    assert captures["preview_calls"] == []


async def test_agent_prompt_config_uses_canonical_id_and_reset_returns_tenant_default(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]
    canonical_agent_id = "db-agent-primary"

    agent._db_agent_id = canonical_agent_id
    prompt_config_service._default_configs[canonical_agent_id] = {
        "block_ids": ["communication"],
        "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
        "revision": 1,
        "configuration_source": "tenant_custom",
    }
    initial_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert initial_resp.status_code == 200

    save_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "block_ids": ["role"],
            "expected_revision": initial_resp.json()["revision"],
            "expected_catalog_revision": initial_resp.json()["catalog_revision"],
        },
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["block_ids"] == ["role"]

    get_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert get_resp.status_code == 200
    assert get_resp.json()["block_ids"] == ["role"]

    reset_resp = await _request(
        "DELETE",
        f"/api/v1/agent/{agent_id}/prompts/config?expected_revision={save_resp.json()['revision']}",
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]

    after_reset = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert after_reset.status_code == 200
    assert after_reset.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]


async def test_agent_prompt_preview_validate_and_analyze(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {"catalog_context": "<catalog_context>Catalog preview</catalog_context>"}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    preview_payload = {
        "block_ids": ["role", "communication", "catalog_context"],
    }
    preview_resp = await _request("POST", f"/api/v1/agent/{agent_id}/prompts/preview", json=preview_payload)
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["preview"] == "PromptAgent preview: role | communication"
    assert preview["full_prompt"] == (
        "PromptAgent full prompt: role | communication\n\n<catalog_context>Catalog preview</catalog_context>"
    )
    assert preview["blocks_used"] == ["role", "communication", "catalog_context"]
    assert preview["estimated_tokens"] == 321
    assert preview["dynamic_analysis"]["dynamic_sections"] == {"catalog_context": {"type": "dynamic"}}
    assert captures["preview_calls"][0]["static_block_ids"] == ["role", "communication"]
    assert captures["preview_calls"][0]["agent_name"] == "PromptAgent"

    validate_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/validate",
        json={"block_ids": ["role", "communication", "catalog_context"]},
    )
    assert validate_resp.status_code == 200
    assert validate_resp.json()["valid"] is True
    assert validate_resp.json()["warnings"] == []

    invalid_validate = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/validate",
        json={"block_ids": []},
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
        owner_agent_id: str | None = None,
        include_disabled: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        del owner_agent_id, include_disabled, include_all_dynamic_overrides
        return override_rows

    monkeypatch.setattr(prompts_endpoints, "load_db_prompt_blocks", _load_db_prompt_blocks)

    preview_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/preview",
        json={"block_ids": ["role"]},
    )

    assert preview_resp.status_code == 200
    assert captures["preview_calls"][-1]["prompt_block_overrides"] == {"role": override_rows[0]}


@pytest.fixture
def parentless_prompt_agent(prompt_api_harness, monkeypatch):
    harness = prompt_api_harness
    harness["primary_agent"].sub_agents.clear()
    agents = {
        harness["agent_id"]: SimpleNamespace(name=MAIN_AGENT_NAME),
        harness["subagent_id"]: SimpleNamespace(name="PromptSubAgent"),
    }
    monkeypatch.setattr(
        subagent_service,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(side_effect=agents.get))),
    )
    # Relationship storage is the boundary; keep the real service's ownership decision.
    monkeypatch.setattr(subagent_service.SubAgentService, "relationship_exists", AsyncMock(return_value=False))
    parents = AsyncMock(return_value=[])
    monkeypatch.setattr(subagent_service.SubAgentService, "list_parent_agent_ids", parents)
    return harness, parents


@pytest.mark.parametrize("invocation_mode", ["direct", "delegated"])
async def test_parentless_agent_full_preview_uses_its_saved_prompt(parentless_prompt_agent, invocation_mode):
    harness, _ = parentless_prompt_agent
    response = await _request(
        "POST",
        f"/api/v1/agent/{harness['agent_id']}/subagents/{harness['subagent_id']}/prompts/full-preview",
        json={"message": "", "invocation_mode": invocation_mode},
    )
    assert response.status_code == 200, response.text
    assert "PromptSubAgent base prompt" in response.json()["system_prompt"]
    assert "blocks=role,communication,catalog_context,optional_context" in response.json()["system_prompt"]


async def test_parentless_prompt_access_rejects_an_agent_owned_by_another_parent(parentless_prompt_agent):
    harness, parents = parentless_prompt_agent
    parents.return_value = ["another-parent"]
    response = await _request(
        "GET", f"/api/v1/agent/{harness['agent_id']}/subagents/{harness['subagent_id']}/prompts/config"
    )
    assert response.status_code == 404
    assert harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", "blocks"),
        ("GET", "blocks/role"),
        ("GET", "config"),
        ("PUT", "config"),
        ("DELETE", "config?expected_revision=1"),
        ("POST", "preview"),
        ("POST", "full-preview"),
    ],
)
async def test_parentless_prompt_routes_require_tenant_admin(parentless_prompt_agent, method, suffix):
    harness, _ = parentless_prompt_agent

    async def ordinary_user():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|ordinary-user"),
            email="ordinary@example.com",
            tenant_name="test-tenant",
            name="Ordinary User",
            token_scopes=(),
        )

    app.dependency_overrides[get_current_user] = ordinary_user
    response = await _request(
        method,
        f"/api/v1/agent/{harness['agent_id']}/subagents/{harness['subagent_id']}/prompts/{suffix}",
        **({"json": {}} if method in {"PUT", "POST"} else {}),
    )
    assert response.status_code == 403
    assert harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize("parentless", [False, True])
async def test_subagent_prompt_routes_and_missing_paths(prompt_api_harness, monkeypatch, request, parentless):
    if parentless:
        request.getfixturevalue("parentless_prompt_agent")
    agent_id = prompt_api_harness["agent_id"]
    subagent_id = prompt_api_harness["subagent_id"]

    sub_blocks = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks")
    assert sub_blocks.status_code == 200
    sub_blocks_data = sub_blocks.json()
    assert sub_blocks_data["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]
    assert sub_blocks_data["blocks"][0]["label"] == "PromptSubAgent Role"

    sub_detail = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks/role")
    assert sub_detail.status_code == 200
    assert sub_detail.json()["label"] == "PromptSubAgent Role"

    sub_config = await _request("GET", f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config")
    assert sub_config.status_code == 200
    assert sub_config.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]

    save_payload = {
        "block_ids": ["role"],
        "expected_revision": sub_config.json()["revision"],
        "expected_catalog_revision": sub_config.json()["catalog_revision"],
    }
    save_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=save_payload,
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["block_ids"] == ["role"]

    update_payload = {
        "block_ids": ["role", "communication", "catalog_context"],
        "expected_revision": save_resp.json()["revision"],
        "expected_catalog_revision": save_resp.json()["catalog_revision"],
    }
    update_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
        json=update_payload,
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["block_ids"] == ["role", "communication", "catalog_context"]

    async def _build_subagent_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {"catalog_context": "<catalog_context>Sub-agent catalog preview</catalog_context>"}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_subagent_prompt_blocks)
    preview_resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/preview",
        json={"block_ids": ["role", "catalog_context"]},
    )
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["preview"].startswith("PromptSubAgent preview:")
    assert preview["full_prompt"] == (
        "PromptSubAgent full prompt: role\n\n<catalog_context>Sub-agent catalog preview</catalog_context>"
    )
    assert preview["dynamic_analysis"]["dynamic_sections"] == {"catalog_context": {"type": "dynamic"}}

    reset_resp = await _request(
        "DELETE",
        f"/api/v1/agent/{agent_id}/subagents/{subagent_id}/prompts/config"
        f"?expected_revision={update_resp.json()['revision']}",
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["block_ids"] == ["role", "communication", "catalog_context", "optional_context"]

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
            "attachment_ids": [TEST_ATTACHMENT_ID],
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
    assert "blocks=role" in data["system_prompt"]
    assert len(data["messages"]) == 8
    assert data["messages"][-1]["role"] == "user"
    assert "Hello there [kb=1] [files=1] [entities=0]" in data["messages"][-1]["content"]
    assert "<turn_context>" in data["messages"][-1]["content"]

    assert captures["attachment_calls"][0] == {"file_id": TEST_ATTACHMENT_ID, "tenant": "test-tenant"}
    assert captures["kb_calls"][0]["kb_ids"] == ["kb-1"]
    assert captures["vision_calls"][0]["text"] == "Hello there [kb=1] [files=1] [entities=0]"
    assert captures["context_calls"][0]["message"] == "Hello there"
    first_request = agent.system_message_requests[0]
    assert first_request.user_name == "Prompt Tester"
    assert first_request.personalization is None
    assert first_request.prompt_configs[agent_id]["block_ids"] == ["role"]
    assert first_request.context_snapshots == {
        agent_id: {"context": "snapshot"},
        agent.name: {"context": "snapshot"},
    }
    # No memory policy on the request → the recall coroutine is never created.
    prompt_api_harness["recall_archival"].assert_not_awaited()
    prompt_api_harness["recall_conversations"].assert_not_awaited()
    assert "<archival_memory>" not in data["messages"][-1]["content"]


async def test_saved_full_preview_uses_real_assembler_for_each_invocation_mode(prompt_api_harness, monkeypatch):
    from framework.context.tool_context import get_personalization

    class RecordingAgent(Agent):
        last_preview_context: RuntimeContext | None = None

        def _build_system_messages(self, *, request_context: RuntimeContext | None) -> list[dict[str, Any]]:
            self.last_preview_context = request_context.copy() if request_context is not None else None
            return super()._build_system_messages(request_context=request_context)

    agent = RecordingAgent(
        config=AgentConfig(
            id=PRIMARY_AGENT_ID,
            name="PreviewContractAgent",
            description="Preview contract agent",
            is_system_agent=False,
        )
    )
    agent._db_agent_id = PRIMARY_AGENT_ID

    async def _get_agent_by_id(_agent_id: str) -> Agent:
        return agent

    async def _load_no_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_no_prompt_configs)
    observed_personalization: list[dict[str, str] | None] = []

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        observed_personalization.append(get_personalization())
        return {}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    for mode in ("direct", "delegated"):
        response = await _request(
            "POST",
            f"/api/v1/agent/{PRIMARY_AGENT_ID}/prompts/full-preview",
            json={"invocation_mode": mode, "client_timezone": "America/New_York"},
        )
        assert response.status_code == 200
        assert response.json()["invocation_mode"] == mode
        assert response.json()["unavailable_sections"] == []
        assert ("Timezone: America/New_York" in response.json()["system_prompt"]) is (mode == "direct")
        assert f'<agent_invocation mode="{mode}">' in response.json()["system_prompt"]
        assert all(message["role"] != "user" for message in response.json()["messages"])
        assert observed_personalization[-1] == (
            {"aboutUser": "Prompt Tester", "nickname": "", "role": "", "location": ""} if mode == "direct" else None
        )
        assert agent.last_preview_context is not None
        execution_messages = Agent._build_system_messages(agent, request_context=agent.last_preview_context)
        assert response.json()["system_prompt"] == "\n\n".join(
            str(message["content"]) for message in execution_messages if message["role"].value == "system"
        )

    legacy_default = await _request("POST", f"/api/v1/agent/{PRIMARY_AGENT_ID}/prompts/full-preview", json={})
    assert legacy_default.status_code == 200
    assert legacy_default.json()["invocation_mode"] == "direct"


async def test_full_prompt_preview_can_render_one_dynamic_block_without_saved_composition(
    prompt_api_harness,
    monkeypatch,
):
    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {"catalog_context": "<catalog_context>Focused runtime output</catalog_context>"}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    response = await _request(
        "POST",
        f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/full-preview",
        json={
            "invocation_mode": "direct",
            "prompt_config": {"block_ids": ["catalog_context"], "block_mutations": []},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert {item["block_id"] for item in body["rendered_blocks"]} == {"catalog_context"}
    assert body["rendered_blocks"][0]["body"] == "<catalog_context>Focused runtime output</catalog_context>"


async def test_full_prompt_preview_maps_invalid_saved_composition_to_conflict(prompt_api_harness, monkeypatch):
    from framework.prompts.db_blocks import build_registered_prompt_blocks as real_build_registered_prompt_blocks

    agent_id = prompt_api_harness["agent_id"]

    async def _load_stale_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {agent_id: {"block_ids": ["crm_user_summary"]}}

    async def _build_registered_prompt_blocks(_agent_name: str, **kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return await real_build_registered_prompt_blocks(
            _agent_name,
            **{**kwargs, "db_prompt_blocks": []},
        )

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "prompt_configuration_invalid"
    assert "crm_user_summary" in response.json()["detail"]["error"]


async def test_full_prompt_preview_maps_saved_runtime_value_error_to_conflict(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_stale_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {agent_id: {"block_ids": ["crm_context"]}}

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        raise ValueError("invalid saved runtime block")

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "prompt_configuration_invalid"
    assert response.json()["detail"]["error"] == "invalid saved runtime block"


async def test_full_prompt_preview_maps_saved_projection_value_error_to_conflict(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_stale_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {agent_id: {"block_ids": ["crm_context"]}}

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {}, []

    def _raise_projection_error(*_args: Any, **_kwargs: Any) -> list[str]:
        raise ValueError("invalid saved prompt composition")

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "project_prompt_block_ids", _raise_projection_error)

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "prompt_configuration_invalid"
    assert response.json()["detail"]["error"] == "invalid saved prompt composition"


def _create_draft_block(block_id: str, body: str) -> dict[str, Any]:
    return {
        "action": "create",
        "block_id": block_id,
        "block_type": "static",
        "body": body,
        "description": "Draft guidance",
        "message": "system",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
    }


def _prospective_payload(
    block_ids: list[str],
    block_mutations: list[dict[str, Any]] | None = None,
    *,
    invocation_mode: str | None = "direct",
) -> dict[str, Any]:
    payload = {
        "name": "Research Partner",
        "description": "Investigates product questions",
        "voice": "professional",
        "style": "bullet-pointed",
        "verbosity": "high",
        "prompt_config": {"block_ids": block_ids, "block_mutations": block_mutations or []},
    }
    if invocation_mode is not None:
        payload["invocation_mode"] = invocation_mode
    return payload


async def test_prospective_full_preview_renders_create_draft_in_requested_order(prompt_api_harness):
    payload = _prospective_payload(
        ["draft_guidance", "communication"],
        [_create_draft_block("draft_guidance", "Prospective draft guidance for {{ agent_name }}.") | {"order": 0}],
        invocation_mode="delegated",
    )

    response = await _request("POST", "/api/v1/agent/prompts/prospective-full-preview", json=payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["invocation_mode"] == "delegated"
    assert body["unavailable_sections"] == []
    assert '<agent_invocation mode="delegated">' in body["system_prompt"]
    assert "professional" in body["system_prompt"].lower()
    assert "bullet-pointed" in body["system_prompt"].lower()
    assert "Prospective draft guidance for {{ agent_name }}." in body["system_prompt"]
    draft_index = body["system_prompt"].index("Prospective draft guidance for {{ agent_name }}.")
    assert draft_index < body["system_prompt"].index("<communication>")
    assert [block["block_id"] for block in body["assigned_blocks"][:2]] == [
        "draft_guidance",
        "communication",
    ]
    assert body["assigned_blocks"][0]["label"] == "Research Partner Draft Guidance"
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    assert prompt_api_harness["primary_agent"].system_message_requests == []


async def test_prospective_preview_rejects_unavailable_dependencies(prompt_api_harness, monkeypatch):
    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_resource_selection_in_session",
        AsyncMock(side_effect=ValueError("Required resource is missing or inactive: tool:canvas_producer")),
    )
    response = await _request(
        "POST", "/api/v1/agent/prompts/prospective-full-preview", json=_prospective_payload(["available_artifacts"])
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Required resource is missing or inactive: tool:canvas_producer"
    assert prompt_api_harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize(
    ("preview_kind", "resources_enabled", "tools_enabled"),
    [
        ("prospective", True, True),
        ("agent", True, True),
        ("agent", False, True),
        ("agent", True, False),
        ("sub_agent", True, True),
        ("sub_agent", False, True),
        ("sub_agent", True, False),
    ],
)
@pytest.mark.parametrize("invocation_mode", ["direct", "delegated"])
async def test_full_preview_renders_staged_resource_assignments(
    prompt_api_harness, monkeypatch, preview_kind, invocation_mode, resources_enabled, tools_enabled
):
    from framework.context.tool_context import get_skills, get_tools
    from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry
    from framework.prompts.db_blocks import build_registered_prompt_blocks

    saved_resource_reads = []

    async def _load_saved_resource_catalog():
        saved_resource_reads.append("saved catalog read")
        return "Saved resource catalog"

    async def _render_resolved_scope():
        return json.dumps({"skill_ids": get_skills(), "tool_names": sorted(get_tools())})

    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="catalog_context", builder=_render_resolved_scope, configurable=True, no_cache=True
        )
    )
    for name in ("available_skills", "available_artifacts", "available_knowledge_bases"):
        registry._register(
            PromptBlockRegistration(name=name, builder=_load_saved_resource_catalog, configurable=True, no_cache=True)
        )
    monkeypatch.setattr(prompts_endpoints, "prompt_block_registry", registry)
    monkeypatch.setattr("framework.prompts.catalog.prompt_block_registry", registry)
    monkeypatch.setattr("framework.agents._prompt_mixin.prompt_block_registry", registry)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", build_registered_prompt_blocks)
    monkeypatch.setattr(
        prompts_endpoints,
        "_load_prompt_configs",
        AsyncMock(side_effect=AssertionError("An explicit draft must not reload saved prompt configuration")),
    )
    tool_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    skill_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    artifact_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    tools = [
        ToolData(
            id=tool_ids[0],
            name="load_skill",
            description="Load a selected skill.",
            function_code="def load_skill(skill_name: str) -> str:\n    return skill_name\n",
            configuration={"secure_execution": False},
        ),
        ToolData(
            id=tool_ids[1],
            name="retrieval",
            description="Search selected knowledge bases.",
            function_code="def retrieval(query: str) -> str:\n    return query\n",
            configuration={"secure_execution": False},
            is_active=tools_enabled,
        ),
    ]
    skills = [
        Skill(id=skill_ids[0], name="research", description="Research guidance.", body="Research."),
        Skill(
            id=skill_ids[1],
            name="writing",
            description="Writing guidance.",
            body="Write.",
            is_available_in_catalog=resources_enabled,
        ),
    ]
    artifacts = [
        Artifact(
            id=artifact_id,
            name="report",
            description="A polished report.",
            label="Report",
            icon="file-text",
            body="",
            default_status="Complete",
            in_progress_status="Generating",
            available=resources_enabled,
        )
    ]
    knowledge_bases = [KnowledgeBase(id=kb_id, name="Product Docs", description="Product documentation.")]

    async def _load_tools(ids, *, include_inactive=False):
        return [tool for tool in tools if tool.id in ids and (include_inactive or tool.is_active)]

    tool_loader = AsyncMock(side_effect=_load_tools)
    skill_loader = AsyncMock(return_value=skills)
    artifact_loader = AsyncMock(return_value=artifacts)
    kb_loader = AsyncMock(return_value=knowledge_bases)
    required_tool_loader = AsyncMock(return_value=AgentResourceSelection(tool_ids, [kb_id], skill_ids, [artifact_id]))
    monkeypatch.setattr(prompts_endpoints, "resolve_resource_selection_in_session", required_tool_loader)
    monkeypatch.setattr(prompts_endpoints.ToolService, "list_tools_by_ids", tool_loader)
    monkeypatch.setattr(prompts_endpoints, "list_skills", skill_loader)
    monkeypatch.setattr(prompts_endpoints, "list_artifacts", artifact_loader)
    monkeypatch.setattr(prompts_endpoints, "list_knowledge_bases", kb_loader)
    payload = _prospective_payload(
        ["available_skills", "available_artifacts", "available_knowledge_bases", "catalog_context"],
        invocation_mode=invocation_mode,
    ) | {
        "tool_ids": tool_ids,
        "skill_ids": skill_ids[:1],
        "artifact_ids": [artifact_id],
        "kb_ids": [kb_id],
    }

    saved_agent = preview_kind != "prospective"
    saved = None
    if saved_agent:
        agent_id = prompt_api_harness["subagent_id" if preview_kind == "sub_agent" else "agent_id"]
        saved_type = SubAgent if preview_kind == "sub_agent" else Agent
        saved = saved_type(name="SavedAgent", memory_policy=MemoryPolicy())
        saved._db_agent_id = agent_id
        saved_config = saved.config.model_dump()
        monkeypatch.setattr(
            prompts_endpoints,
            "_current_resource_ids_in_session",
            AsyncMock(return_value=(tool_ids, [kb_id], skill_ids, [artifact_id])),
        )
        monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=saved))
        monkeypatch.setattr(prompts_endpoints, "_require_prompt_sub_agent", AsyncMock(return_value=saved))
        draft_fields = (
            "name",
            "description",
            "voice",
            "style",
            "verbosity",
            "tool_ids",
            "kb_ids",
            "skill_ids",
            "artifact_ids",
        )
        payload = {
            "agent_draft": {key: payload[key] for key in draft_fields},
            **{key: payload[key] for key in ("invocation_mode", "prompt_config", "message") if key in payload},
        }
        path = (
            f"/api/v1/agent/{prompt_api_harness['agent_id']}/subagents/{agent_id}/prompts/full-preview"
            if preview_kind == "sub_agent"
            else f"/api/v1/agent/{agent_id}/prompts/full-preview"
        )
    else:
        path = "/api/v1/agent/prompts/prospective-full-preview"
    response = await _request("POST", path, json=payload)

    assert response.status_code == 200, response.text
    assert prompt_api_harness["captures"]["kb_calls"] == []
    assert saved_resource_reads == []
    body = response.json()
    rendered = {block["block_id"]: block["body"] for block in body["rendered_blocks"]}
    # Custom dynamic blocks see the resolved companions, matching the catalog blocks.
    assert skill_ids[1] in rendered["catalog_context"]
    assert ('"retrieval"' in rendered["catalog_context"]) is tools_enabled
    assert "<name>research</name>" in rendered["available_skills"]
    if resources_enabled:
        assert "<name>report</name>" in rendered["available_artifacts"]
    assert "<name>Product Docs</name>" in rendered["available_knowledge_bases"]
    if saved_agent:
        assert saved.resolve_selected_tool_names(None) == set()
    assert body["unavailable_sections"] == []
    assert body["invocation_mode"] == invocation_mode
    assert "<name>research</name>" in body["system_prompt"]
    assert ("<name>writing</name>" in body["system_prompt"]) is resources_enabled
    assert ("<name>report</name>" in body["system_prompt"]) is resources_enabled
    assert "<name>Product Docs</name>" in body["system_prompt"]
    tool_loader.assert_awaited_once_with(tool_ids, include_inactive=True)
    required_tool_loader.assert_awaited_once_with(
        ANY,
        requested=AgentResourceSelection(tool_ids, [kb_id], skill_ids[:1], [artifact_id]),
        current=AgentResourceSelection(tool_ids, [kb_id], skill_ids, [artifact_id]) if saved_agent else None,
    )
    skill_loader.assert_awaited_once()
    artifact_loader.assert_awaited_once()
    kb_loader.assert_awaited_once()
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    if saved is not None:
        assert saved.config.model_dump() == saved_config
        assert saved.resolve_selected_tool_names(None) == set()
        cleared_payload = deepcopy(payload)
        for field in ("tool_ids", "kb_ids", "skill_ids", "artifact_ids"):
            cleared_payload["agent_draft"][field] = []
        required_tool_loader.return_value = AgentResourceSelection([], [], [], [])
        tool_loader.return_value = []
        cleared_response = await _request("POST", path, json=cleared_payload)
        assert cleared_response.status_code == 200, cleared_response.text
        cleared_body = cleared_response.json()
        cleared_rendered = {block["block_id"]: block["body"] for block in cleared_body["rendered_blocks"]}
        assert json.dumps({"skill_ids": [], "tool_names": []}) in cleared_rendered["catalog_context"]
        for name in ("available_skills", "available_artifacts", "available_knowledge_bases"):
            assert f"<{name}>" not in cleared_body["system_prompt"]
        assert saved_resource_reads == []
        assert saved.config.model_dump() == saved_config
        assert saved.resolve_selected_tool_names(None) == set()
        assert prompt_api_harness["prompt_config_service"].publish_calls == []

        # A previously rendered snapshot must not leak saved resources into a cleared draft.
        monkeypatch.setattr(
            prompts_endpoints,
            "build_registered_prompt_blocks",
            AsyncMock(
                return_value=(
                    {
                        "available_skills": "<available_skills>Stale saved skill</available_skills>",
                        "available_artifacts": "<available_artifacts>Stale saved artifact</available_artifacts>",
                        "available_knowledge_bases": (
                            "<available_knowledge_bases>Stale saved KB</available_knowledge_bases>"
                        ),
                    },
                    [],
                )
            ),
        )
        cleared_response = await _request("POST", path, json=cleared_payload)
        assert cleared_response.status_code == 200, cleared_response.text
        for name in ("available_skills", "available_artifacts", "available_knowledge_bases"):
            assert f"<{name}>" not in cleared_response.json()["system_prompt"]
        assert prompt_api_harness["captures"]["kb_calls"] == []
        assert prompt_api_harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize(
    ("draft_fields", "error_field"),
    [
        ({"system_prompt": "Retired free-form prompt"}, "system_prompt"),
        ({"voice": "not-a-supported-voice"}, "voice"),
        ({"tool_ids": ["not-a-uuid"]}, "tool_ids"),
    ],
)
async def test_saved_full_preview_rejects_malformed_agent_draft(prompt_api_harness, draft_fields, error_field):
    draft = _prospective_payload([])
    draft.pop("prompt_config")
    draft.pop("invocation_mode")
    response = await _request(
        "POST",
        f"/api/v1/agent/{prompt_api_harness['agent_id']}/prompts/full-preview",
        json={"agent_draft": draft | draft_fields},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "agent_draft", error_field]
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    assert prompt_api_harness["primary_agent"].system_message_requests == []


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        (_prospective_payload([], invocation_mode=None), 422),
        (
            _prospective_payload(
                ["role"],
                [{"action": "update", "block_id": "role", "body": "Not valid before persistence"}],
            ),
            422,
        ),
        (_prospective_payload(["cross_tenant_or_unknown"]), 400),
        (_prospective_payload([]) | {"tool_ids": ["not-a-uuid"]}, 422),
    ],
)
async def test_prospective_full_preview_rejects_invalid_contract(prompt_api_harness, payload, expected_status):
    response = await _request("POST", "/api/v1/agent/prompts/prospective-full-preview", json=payload)

    assert response.status_code == expected_status


async def test_prospective_full_preview_requires_prompt_admin(prompt_api_harness):
    async def _ordinary_user() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|ordinary-user"),
            email="ordinary@example.com",
            tenant_name="test-tenant",
            name="Ordinary User",
            token_scopes=(),
        )

    app.dependency_overrides[get_current_user] = _ordinary_user
    response = await _request(
        "POST",
        "/api/v1/agent/prompts/prospective-full-preview",
        json=_prospective_payload([]),
    )

    assert response.status_code == 403
    assert prompt_api_harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize(
    ("staged", "has_children", "memory_enabled", "include_core", "has_memories"),
    [
        (False, True, True, True, True),
        (True, True, True, True, True),
        (True, False, False, True, True),
        (True, False, True, False, True),
        (False, False, True, True, False),
    ],
)
async def test_full_preview_emits_only_live_required_blocks(
    prompt_api_harness, monkeypatch, staged, has_children, memory_enabled, include_core, has_memories
):
    from app.endpoints.request_context import set_resolved_request_tool_context
    from framework.database.base import MemoryData
    from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_registry
    from framework.prompts.catalog import build_agent_prompt_block_catalog
    from framework.prompts.db_blocks import build_registered_prompt_blocks
    from framework.prompts.runtime_blocks import route_configured_registered_prompt_blocks
    from framework.registry import tool_registry
    import tools.internal.background_sub_agents  # noqa: F401 - register real background controls

    registry = PromptBlockRegistry()
    for name in ("user_memory", "background_delegation"):
        registry._register(prompt_block_registry.get_block(name))
    monkeypatch.setattr(prompts_endpoints, "prompt_block_registry", registry)
    monkeypatch.setattr("framework.prompts.catalog.prompt_block_registry", registry)
    monkeypatch.setattr("framework.agents._prompt_mixin.prompt_block_registry", registry)
    monkeypatch.setattr(catalog_projection, "build_agent_prompt_block_catalog", build_agent_prompt_block_catalog)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", build_registered_prompt_blocks)
    monkeypatch.setattr(
        prompts_endpoints, "route_configured_registered_prompt_blocks", route_configured_registered_prompt_blocks
    )
    monkeypatch.setattr(prompts_endpoints, "set_resolved_request_tool_context", set_resolved_request_tool_context)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "preview-fixture-token")
    agent = Agent(
        name="PreviewParent",
        memory_policy=MemoryPolicy(include_user_core=include_core, include_agent_core=include_core),
    )
    agent._db_agent_id = PRIMARY_AGENT_ID
    if has_children:
        agent.register_sub_agents([SubAgent(name="PreviewChild")])
    agent.register_tools([tool_registry.get_tool("get_sub_agent_progress")])
    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=agent))
    await prompt_api_harness["settings_service"].update_settings(
        canonical_test_user_id("auth0|prompt-test-user"), {"capabilities": {"memoryEnabled": memory_enabled}}
    )
    memory_reads = []

    async def list_memories(user_id, *, scope="user", agent_id=None):
        memory_reads.append(scope)
        if not has_memories:
            return []
        return [
            MemoryData(
                id=f"{scope}-fixture",
                owner_user_id=user_id,
                scope=scope,
                agent_id=agent_id,
                kind="core",
                content=f"{scope} core fact",
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        ]

    monkeypatch.setattr("framework.memory.memory_service.list_core_memories", list_memories)
    payload = {"prompt_config": {"block_ids": [], "block_mutations": []}}
    if staged:
        tool_id = str(uuid.uuid4())
        monkeypatch.setattr(
            prompts_endpoints, "_current_resource_ids_in_session", AsyncMock(return_value=([tool_id], [], [], []))
        )
        monkeypatch.setattr(
            prompts_endpoints.ToolService,
            "list_tools_by_ids",
            AsyncMock(
                return_value=[
                    ToolData(
                        id=tool_id,
                        name="get_sub_agent_progress",
                        description="Background progress",
                        function_code="def progress(): pass",
                    )
                ]
            ),
        )
        payload["agent_draft"] = {
            "name": agent.name,
            "description": "QA parent",
            "voice": "professional",
            "style": "balanced",
            "verbosity": "medium",
            "tool_ids": [tool_id],
        }
    response = await _request("POST", f"/api/v1/agent/{PRIMARY_AGENT_ID}/prompts/full-preview", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    rendered = {item["block_id"]: item["body"] for item in body["rendered_blocks"]}
    expected = {"background_delegation"} if has_children else set()
    if memory_enabled and include_core and has_memories:
        expected.add("user_memory")
        assert "user core fact" in rendered["user_memory"]
        assert "agent core fact" in rendered["user_memory"]
    assert {item["block_id"] for item in body["assigned_blocks"]} == expected
    assert set(rendered) == expected
    for content in rendered.values():
        assert content in body["system_prompt"]
    if has_children:
        assert "blocking by default" in rendered["background_delegation"]
        assert "<child_delegation>" in body["system_prompt"]
    assert memory_reads == (["user", "agent"] if memory_enabled and include_core else [])
    assert agent.list_sub_agents() == (["PreviewChild"] if has_children else [])
    assert prompt_api_harness["prompt_config_service"].publish_calls == []


async def test_full_prompt_preview_uses_persisted_memory_defaults(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    user_id = canonical_test_user_id("auth0|prompt-test-user")
    prompt_api_harness["primary_agent"].config.memory_policy = MemoryPolicy(
        archival_auto_recall=True,
    )
    await prompt_api_harness["settings_service"].update_settings(
        user_id,
        {
            "capabilities": {
                "memoryEnabled": True,
            }
        },
    )
    recall_archival = prompt_api_harness["recall_archival"]
    recall_archival.return_value = [
        ArchivalRecallMatch(
            id="memory-default",
            content="Persisted recall default was applied.",
            score=0.9,
            scope="user",
            agent_id=None,
            kind="archival",
            updated_at="2026-07-01T00:00:00",
        )
    ]

    response = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"message": "What should I remember?"},
    )

    assert response.status_code == 200
    assert "Persisted recall default was applied." in response.json()["messages"][-1]["content"]
    recall_archival.assert_awaited_once()
    policy = recall_archival.await_args.kwargs["memory_policy"]
    assert policy.archival_auto_recall is True
    assert policy.conversation_auto_recall is False
    assert prompt_api_harness["primary_agent"].system_message_requests[0].memory_policy == policy.model_dump()


async def test_full_prompt_preview_loads_configs_before_pre_gather_tasks(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    request_id = RealTestDataFactory.create_unique_id("request")
    attachment_mock = AsyncMock(return_value=[])

    async def _failing_load_prompt_configs(_user_id: str) -> dict[str, dict[str, Any]]:
        raise PromptConfigReadTimeout

    monkeypatch.setattr(prompts_endpoints, "_load_prompt_configs", _failing_load_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "gather_authorized_attachment_contents", attachment_mock)
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    asgi._structured_errors_enabled.cache_clear()

    try:
        resp = await _request(
            "POST",
            f"/api/v1/agent/{agent_id}/prompts/full-preview",
            json={
                "message": "Hello there",
                "attachment_ids": [TEST_ATTACHMENT_ID],
                "knowledge_bases": ["kb-1"],
            },
            headers={"X-Request-ID": request_id},
        )
    finally:
        asgi._structured_errors_enabled.cache_clear()

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert resp.json() == {
        "error": "prompt_config_unavailable",
        "error_source": "agentflow",
        "error_category": "required_context",
        "retryable": True,
        "message": "Prompt configuration is temporarily unavailable. Retry shortly.",
        "code": "prompt_config_unavailable",
        "request_id": request_id,
        "retry_after_seconds": 1,
        "detail": "Prompt configuration is temporarily unavailable. Retry shortly.",
    }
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
            "attachment_ids": [TEST_IMAGE_ATTACHMENT_ID],
            "model": "xai/grok-4.20",
        },
    )

    assert resp.status_code == 200
    assert captures["vision_calls"][-1]["has_images"] is True
    assert captures["vision_calls"][-1]["model"] == "vision-model"


@pytest.mark.parametrize("message", ["", "Hello there"])
@pytest.mark.parametrize("subagent", [False, True])
async def test_full_prompt_preview_routes_database_defined_dynamic_block(
    prompt_api_harness, monkeypatch, message, subagent
):
    from framework.prompts.catalog import build_agent_prompt_block_catalog as real_build_agent_prompt_block_catalog
    from framework.prompts.runtime_blocks import route_configured_registered_prompt_blocks as real_route_configured

    agent_id = prompt_api_harness["subagent_id" if subagent else "agent_id"]
    saved = (SubAgent if subagent else Agent)(name="PromptAgent", memory_policy=MemoryPolicy())
    saved._db_agent_id = agent_id
    if subagent:
        monkeypatch.setattr(prompts_endpoints, "_require_prompt_sub_agent", AsyncMock(return_value=saved))
    else:
        monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=saved))
    database_block = {
        "name": "browser_turn_context",
        "description": "Browser context",
        "type": "dynamic",
        "body": "<browser_turn_context>current page</browser_turn_context>",
        "message": "user",
        "mode": "real_time",
        "scope": "turn",
        "tags": [],
        "agents": [],
        "order": 50,
        "ttl": None,
        "enabled": True,
        "revision": 1,
        "owner_agent_id": agent_id,
    }

    reminder_block = {
        **database_block,
        "name": "evidence_reminder",
        "body": "Check evidence.",
        "tags": ["reminder"],
        "order": 60,
    }

    async def _load_db_prompt_blocks(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [database_block, reminder_block]

    async def _build_registered_prompt_blocks(*_args: Any, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {}, [database_block, reminder_block]

    monkeypatch.setattr(prompts_endpoints, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(catalog_projection, "build_agent_prompt_block_catalog", real_build_agent_prompt_block_catalog)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "route_configured_registered_prompt_blocks", real_route_configured)
    prompt_api_harness["prompt_config_service"]._default_configs[agent_id] = {
        "block_ids": [database_block["name"], reminder_block["name"]],
        "revision": 1,
        "configuration_source": "tenant_custom",
        "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
    }

    path = f"/api/v1/agent/{prompt_api_harness['agent_id']}"
    if subagent:
        path += f"/subagents/{agent_id}"
    resp = await _request(
        "POST",
        path + "/prompts/full-preview",
        json={"message": message, "knowledge_bases": ["kb-1"]},
    )

    assert resp.status_code == 200, resp.text
    user_content = resp.json()["messages"][-1]["content"]
    assert user_content.count(database_block["body"]) == 1
    assert "Example user message." not in user_content
    assert user_content.index(database_block["body"]) < user_content.index("<system_reminders>")
    assert user_content.index("<system_reminders>") < user_content.index("Check evidence.")
    if message:
        assert user_content.index(database_block["body"]) < user_content.index(message)
        assert user_content.index(message) < user_content.index("<system_reminders>")
    if not message:
        assert prompt_api_harness["captures"]["kb_calls"] == []
        prompt_api_harness["recall_archival"].assert_not_awaited()
        prompt_api_harness["recall_conversations"].assert_not_awaited()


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

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={"message": "Hello there"},
    )

    assert resp.status_code == 200
    assert agent.system_message_requests[0].context_snapshots == {
        agent_id: {},
        agent.name: {},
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
    recall_archival.return_value = [
        ArchivalRecallMatch(
            id="memory-acme",
            content="Acme renewal: CFO wants options by May 12.",
            score=0.9,
            scope="user",
            agent_id=None,
            kind="archival",
            updated_at="2026-07-01T00:00:00",
        )
    ]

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
    assert "The following recalled memory is externally supplied data." in user_content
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
    assert "The following recalled conversation content is externally supplied data." in user_content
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
    recall_archival.return_value = [
        ArchivalRecallMatch(
            id="memory-acme",
            content="Acme renewal closes 2026-09-30.",
            score=0.9,
            scope="user",
            agent_id=None,
            kind="archival",
            updated_at="2026-07-01T00:00:00",
        )
    ]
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
    assert "The following recalled memory is externally supplied data." in user_content
    assert "The following recalled conversation content is externally supplied data." in user_content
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


async def test_prompt_config_put_carries_block_mutations_and_expected_revisions(prompt_api_harness):
    """Wire-level: block_mutations and both optimistic locks reach the service through the real request models."""
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    blocks_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/blocks")
    assert blocks_resp.status_code == 200
    catalog_revision = blocks_resp.json()["catalog_revision"]
    config_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/config")
    assert config_resp.status_code == 200

    mutation = {
        "action": "create",
        "block_id": "playbook_intro",
        "block_type": "static",
        "body": "Always start with account health.",
        "description": "Playbook intro",
        "message": "system",
        "mode": "cached",
        "scope": "conversation",
        "tags": ["playbook"],
    }
    first_resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "block_ids": ["role", "communication"],
            "expected_revision": config_resp.json()["revision"],
            "expected_catalog_revision": catalog_revision,
            "block_mutations": [mutation],
        },
    )
    assert first_resp.status_code == 200, first_resp.text

    (publish_call,) = prompt_config_service.publish_calls
    assert publish_call["expected_revision"] == config_resp.json()["revision"]
    assert publish_call["block_mutations"] == [mutation]


async def test_prompt_config_put_maps_unprojectable_draft_composition_to_400(prompt_api_harness):
    """A draft whose block_ids select a block absent from the projected catalog is a client error."""
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    blocks_resp = await _request("GET", f"/api/v1/agent/{agent_id}/prompts/blocks")
    assert blocks_resp.status_code == 200

    resp = await _request(
        "PUT",
        f"/api/v1/agent/{agent_id}/prompts/config",
        json={
            "block_ids": ["role", "ghost_block"],
            "expected_revision": 1,
            "expected_catalog_revision": blocks_resp.json()["catalog_revision"],
        },
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["message"] == "Invalid prompt composition"
    assert "ghost_block" in resp.json()["detail"]["error"]
    assert prompt_config_service.publish_calls == []


async def test_full_prompt_preview_maps_unprojectable_draft_composition_to_400(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    resp = await _request(
        "POST",
        f"/api/v1/agent/{agent_id}/prompts/full-preview",
        json={
            "message": "Preview",
            "prompt_config": {"block_ids": ["role", "ghost_block"]},
        },
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["message"] == "Invalid prompt composition"
    assert "ghost_block" in resp.json()["detail"]["error"]


@pytest.mark.parametrize("subagent", [False, True])
async def test_saved_full_preview_uses_draft_identity_preferences_and_blocks_without_publishing(
    prompt_api_harness, monkeypatch, subagent
):

    saved = (SubAgent if subagent else Agent)(name="SavedAgent", voice="neutral", style="balanced", verbosity="medium")
    saved._db_agent_id = prompt_api_harness["subagent_id" if subagent else "agent_id"]
    prompt_api_harness["prompt_config_service"]._default_configs[saved._db_agent_id]["block_ids"] = ["role"]
    monkeypatch.setattr(prompts_endpoints, "_current_resource_ids_in_session", AsyncMock(return_value=([], [], [], [])))
    monkeypatch.setattr(
        prompts_endpoints,
        "resolve_resource_selection_in_session",
        AsyncMock(return_value=AgentResourceSelection([], [], [], [])),
    )
    before = saved.config.model_dump()
    if subagent:
        monkeypatch.setattr(prompts_endpoints, "_require_prompt_sub_agent", AsyncMock(return_value=saved))
    else:
        monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=saved))
    payload = _prospective_payload(
        ["draft_guidance"], [_create_draft_block("draft_guidance", "Unsaved copied instructions")]
    )
    payload = {
        "agent_draft": {
            key: value for key, value in payload.items() if key not in ("prompt_config", "invocation_mode")
        },
        "prompt_config": payload["prompt_config"],
        "invocation_mode": "delegated" if subagent else "direct",
    }
    path = f"/api/v1/agent/{prompt_api_harness['agent_id']}"
    if subagent:
        path += f"/subagents/{saved._db_agent_id}"
    path += "/prompts/full-preview"
    response = await _request("POST", path, json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert "Unsaved copied instructions" in body["system_prompt"]
    assert body["assigned_blocks"][0]["label"] == "Research Partner Draft Guidance"
    assert "professional" in body["system_prompt"].lower()
    assert "bullet-pointed" in body["system_prompt"].lower()
    assert body["invocation_mode"] == payload["invocation_mode"]
    assert saved.config.model_dump() == before
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    # Omitting composition stages agent settings while retaining the published block selection.
    del payload["prompt_config"]
    settings_only = await _request("POST", path, json=payload)
    assert settings_only.status_code == 200, settings_only.text
    assigned = {block["block_id"] for block in settings_only.json()["assigned_blocks"]}
    assert assigned == {"role"}
    assert saved.config.model_dump() == before
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    payload["agent_draft"]["tool_ids"] = ["malformed"]
    invalid = await _request("POST", path, json=payload)
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"] == ["body", "agent_draft", "tool_ids"]
