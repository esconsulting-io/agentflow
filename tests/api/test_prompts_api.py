#!/usr/bin/env python3
"""Deterministic ASGI coverage for prompt configuration endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from app.api_errors import ApiError
from app.asgi import app
from app.endpoints import (
    agent_assignment_routes,
    chat_preparation as chat_preparation_endpoints,
    prompts as prompts_endpoints,
)
from app.middleware.auth import get_current_user
from config.agent_identity import MAIN_AGENT_NAME
from framework.agents._turn_tools_mixin import TurnTools
from framework.agents.agent import Agent
import framework.agents.configuration_service as agent_configuration_service
from framework.agents.sub_agent import SubAgent
from framework.artifacts import Artifact
from framework.context.document_rendering import AttachedDocument
from framework.context.entity_resolvers import ResolvedMention, UnavailableContextRef
from framework.database.base import PromptBlockData
from framework.error_codes import ErrorCode
from framework.execution.runtime_context import RuntimeContext
from framework.extensions import RequestUserProfile
from framework.identity.principal import AuthenticatedPrincipal
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.knowledge.catalog import KnowledgeBaseCatalogEntry
from framework.knowledge.kb_lookup import KnowledgeBaseLoadFailure
from framework.knowledge.kb_retrieval_options import KBRetrievalOptions
from framework.memory.auto_recall import AutoRecallOutcome
from framework.memory.recall import MemoryRecallMatch
from framework.memory_policy import MemoryPolicy
from framework.models.agent_models import AgentConfig
from framework.models.tool_data import ToolData
from framework.personalization import extract_personalization
from framework.prompts.catalog import PromptBlockCapabilities, PromptBlockCatalogItem
import framework.prompts.catalog_projection as catalog_projection
from framework.prompts.prompt_config_service import PromptConfigReadTimeout, PromptConfigRevisionConflict
from framework.prompts.runtime_blocks import RuntimePromptBlockGroups, compose_user_content_with_runtime_context
from framework.resource_catalog import RuntimeResourceCatalog
from framework.settings.reader import DEFAULT_SETTINGS
from framework.utils.prompt_validation import (
    validate_prompt_block_ids,
)
from framework.utils.settings_merge import merge_settings_objects
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.fixtures.runtime_resources import bind_runtime_artifact_types_fixture
from tests.fixtures.skills import build_skill
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"
TEST_IMAGE_ATTACHMENT_ID = "22222222-2222-4222-8222-222222222222"

PRIMARY_AGENT_ID = "agent-1"
PRIMARY_SUBAGENT_ID = "subagent-1"
MISSING_AGENT_ID = "agent-missing"
MISSING_BLOCK_ID = "missing-block"
MISSING_SUBAGENT_ID = "missing-subagent"


class FakeAgent:
    def __init__(self, name: str):
        self.name = name
        self.role = "sub_agent" if name == "PromptSubAgent" else "agent"
        self.config = SimpleNamespace(
            llm_config={"model": "openai/gpt-5.4"},
            memory_policy=MemoryPolicy(),
            retrieval_mode="both",
            kb_retrieval_options=KBRetrievalOptions(),
        )

        self._db_agent_id: str | None = None
        self.sub_agents: dict[str, FakeAgent] = {}
        self.system_message_requests: list[RuntimeContext] = []

    async def bind_runtime_artifact_types(self, request_context: RuntimeContext, **_kwargs) -> frozenset[str]:  # noqa: ARG002
        # The fake agent has no artifact assignments.
        bind_runtime_artifact_types_fixture(frozenset())
        return frozenset()

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
        return set()

    async def resolve_turn_tools(
        self, _selected_tools, *, request_context: RuntimeContext, retrieval_mode
    ) -> TurnTools:
        await self.bind_runtime_artifact_types(request_context)
        return TurnTools(definitions=[], names=set(), artifact_types=frozenset())

    def _build_persisted_runtime_user_context_blocks(self, _request_context: RuntimeContext) -> list:
        return []

    def _resolve_selected_tool_definitions(self, _selected_tools, *, request_context):
        return []

    def _build_system_messages(self, request_context: RuntimeContext, rendered_parts=None) -> list[dict[str, str]]:  # noqa: ARG002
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
        return merge_settings_objects(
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
        current.update(merge_settings_objects(current, payload))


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
    ) -> SimpleNamespace:
        user_configs = self._configs.setdefault(user_id, {})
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
        return SimpleNamespace(**{"custom_instructions": None, **deepcopy(config)}) if config is not None else None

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
        block_mutations: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[PromptBlockData]]:
        del role
        selected = list(validate_prompt_block_ids(block_ids, field_name="block_ids"))
        projected: list[PromptBlockData] = []
        for mutation in block_mutations:
            if mutation["action"] == "update" and mutation.get("body") is not None:
                raise ValueError("fake prompt block updates are not supported")
            if mutation["action"] == "create":
                projected.append(
                    prompt_block_row(
                        mutation["block_id"],
                        type=mutation["block_type"],
                        id=f"draft:{mutation['block_id']}",
                        description=mutation["description"],
                        message=mutation["message"],
                        mode=mutation["mode"],
                        scope=mutation["scope"],
                        tags=mutation["tags"],
                        order=mutation.get("order"),
                        owner_agent_id=agent_id,
                        available=mutation.get("available", True),
                        body=mutation["body"],
                    )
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
        actor_user_id: str,
        expected_revision: int,
        block_mutations: list[dict[str, Any]],
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> SimpleNamespace:
        del actor_user_id, agent_name, role
        self.publish_calls.append(
            {
                "agent_id": agent_id,
                "expected_revision": expected_revision,
                "block_mutations": deepcopy(block_mutations),
            }
        )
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


@pytest.fixture
def prompt_api_harness(app_dependency_overrides, monkeypatch):
    from framework.knowledge import knowledge_base_scope_service

    monkeypatch.setattr(
        knowledge_base_scope_service, "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    monkeypatch.setattr(
        prompts_endpoints, "visible_knowledge_base_ids", AsyncMock(side_effect=lambda _req, _user, ids: ids)
    )

    # Catalog composition owns its database boundary; real dependency closure is
    # covered by the PostgreSQL draft-preview flow. This harness owns HTTP scope,
    # prompt ordering, and the absence of writes.
    async def compose_resources(*, selected=None, **_kwargs):
        if selected is None:
            return RuntimeResourceCatalog(skills=[], artifacts=[])
        return selected

    monkeypatch.setattr("framework.runtime_resources.composition.runtime_resource_catalog", compose_resources)
    monkeypatch.setattr("app.endpoints.prompts.runtime_resource_catalog", compose_resources)
    monkeypatch.setattr("app.candidate_config.runtime_resource_catalog", compose_resources)
    monkeypatch.setattr(prompts_endpoints.ToolService, "list_tools_by_names", AsyncMock(return_value=[]))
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
        "attachment_calls": [],
        "kb_calls": [],
        "vision_calls": [],
        "context_calls": [],
    }

    recall_archival_mock = AsyncMock(return_value=AutoRecallOutcome(()))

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
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent '{agent_id}' not found.")

    class _PromptStateDatabase:
        """The agent, prompt-config and prompt-block reads the endpoints make, served from the fakes above."""

        async def get_agent(self, agent_id: str, *, session: Any = None) -> Any:
            del session
            try:
                agent = await _get_agent_by_id(agent_id)
            except ApiError:
                return None
            return SimpleNamespace(name=agent.name, is_active=True, catalog_entry=agent, created_by_user_id=None)

        async def get_prompt_config(self, config_key: str, _user_id: str | None, *, session: Any = None) -> Any:
            del session
            return await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)

        async def list_prompt_blocks(self, *, owner_agent_id: str, session: Any = None) -> list[dict[str, Any]]:
            del owner_agent_id, session
            return await catalog_projection.load_db_prompt_blocks(None, include_unavailable=True)

    @asynccontextmanager
    async def _metadata_read_session(_db: Any, *, agent_id: str, session: Any = None) -> AsyncIterator[Any]:
        del agent_id
        yield session

    async def _get_settings_service() -> InMemorySettingsService:
        return settings_service

    async def _get_prompt_config_service() -> InMemoryPromptConfigService:
        return prompt_config_service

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
        rows_by_name = {row.name: row for row in db_prompt_blocks or []}
        rows_by_name.update(prompt_block_overrides or {})
        known_ids = {spec[0] for spec in specs}
        specs.extend(
            (
                block_id,
                block_id.replace("_", " ").title(),
                "custom",
                row.type,
                row.message,
                row.scope,
                row.order if row.order is not None else 10_000,
            )
            for block_id, row in rows_by_name.items()
            if block_id not in known_ids
        )
        items: list[PromptBlockCatalogItem] = []
        for block_id, label, category, block_type, message, scope, order in specs:
            row = rows_by_name.get(block_id)
            available = row.available if row is not None else True
            body = row.body if row is not None else None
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
                    ownership="tenant" if row is not None else "framework",
                    lane="agent_instructions" if message == "system" else "user_turn_context",
                    body=body,
                    message=message,
                    mode="cached",
                    scope=scope,
                    tags=[],
                    order=order,
                    ttl=None,
                    available=available,
                    revision=row.revision if row is not None else None,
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
                    target_agents=[],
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
        return _build_prompt_block_catalog(
            agent_name=agent_name,
            role=role,
            db_prompt_blocks=db_prompt_blocks,
        )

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
                    "file_id": file_id,
                    "original_name": f"{file_id}.txt",
                    "file_type": ".txt",
                    "processing_status": "ready",
                    "processing_error": None,
                    "content_preview_truncated": False,
                },
                "content": {"text": f"attachment:{file_id}", "summary": ""},
            }
            for file_id in attachment_ids
        ]

    def _build_user_content(
        enriched_text: str,
        file_contents: list[dict[str, Any]],
        image_detail: str,
    ) -> str | list[dict[str, Any]]:
        captures["vision_calls"].append(
            {"text": enriched_text, "file_contents": file_contents, "image_detail": image_detail}
        )
        return enriched_text

    async def _resolve_requested_agent_knowledge_base_scope(
        *,
        agent_db_id: str | None,
        agent_name: str,
        requested_kb_ids: list[str] | None,
        current_user: AuthenticatedPrincipal,
        http_request=None,
        resolve_default_catalog: bool = False,
    ) -> list[str] | None:
        return None if requested_kb_ids is None else list(requested_kb_ids)

    async def _automatic_knowledge_search(
        *,
        kb_ids: list[str],
        query: str,
        options: Any,
        conversation_history: list[dict[str, Any]] | None,
    ) -> AutomaticKnowledgeSearch:
        params = options.to_search_params(query=query, conversation_history=conversation_history)
        captures["kb_calls"].append(
            {
                "query": params.query,
                "kb_ids": list(kb_ids),
                "limit": params.top_k,
                "search_type": params.search_type.value if hasattr(params.search_type, "value") else params.search_type,
                "similarity_threshold": params.similarity_threshold,
                "enable_query_rewrite": params.enable_query_rewrite,
                "neighbors": params.neighboring_chunks_count,
                "query_variant_count": params.query_variant_count,
            }
        )
        return AutomaticKnowledgeSearch(
            {
                "results": [
                    {
                        "kb_id": kb_ids[0],
                        "content": "kb-result",
                        "score": 0.91,
                    }
                ],
                "total_results": 1,
                "search_metadata": {},
            },
            (),
        )

    def _build_llm_input_with_context_tags(
        message: str,
        kb_results: dict[str, Any] | None,
        attachments: list[AttachedDocument],
        entities: list[ResolvedMention] | None = None,
        unavailable: list[UnavailableContextRef] | None = None,
        **_kwargs: Any,
    ) -> SimpleNamespace:
        captures["context_calls"].append(
            {
                "message": message,
                "kb_results": kb_results,
                "attachments": attachments,
                "entities": entities,
                "unavailable": unavailable,
            }
        )
        kb_count = kb_results["total_results"] if kb_results else 0
        entity_count = len(entities or [])
        return SimpleNamespace(
            llm_input=f"{message} [kb={kb_count}] [files={len(attachments)}] [entities={entity_count}]"
        )

    def _build_request_context(
        *,
        current_user: AuthenticatedPrincipal,
        agent_name: str | None = None,
        user_settings: dict[str, Any],
        user_timezone: str | None,
        user_profile: RequestUserProfile | None = None,
        prompt_configs: dict[str, Any] | None = None,
        session_context: dict[str, Any] | None = None,
    ) -> RuntimeContext:
        request_context = RuntimeContext(
            memory_enabled=True,
            user_name=current_user.name,
            user_email=current_user.email,
            user_company=current_user.tenant_name,
            user_timezone=user_timezone,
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

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_unavailable: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        del owner_agent_id, include_unavailable, include_all_dynamic_overrides
        return []

    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", _get_agent_by_id)
    prompt_state_database = AsyncMock(return_value=_PromptStateDatabase())
    monkeypatch.setattr(prompts_endpoints, "get_database", prompt_state_database)
    monkeypatch.setattr(prompts_endpoints, "PromptStore", lambda db: db)
    monkeypatch.setattr(agent_assignment_routes, "get_database", prompt_state_database)
    monkeypatch.setattr(agent_assignment_routes, "AgentDefinitionStore", lambda db: db)
    monkeypatch.setattr(agent_configuration_service, "AgentDefinitionStore", lambda db: db)
    monkeypatch.setattr(prompts_endpoints, "agent_metadata_read_session", _metadata_read_session)
    monkeypatch.setattr(prompts_endpoints, "agent_catalog_entry", lambda config: config.catalog_entry)
    monkeypatch.setattr(
        agent_configuration_service,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(return_value=None))),
    )
    monkeypatch.setattr(prompts_endpoints, "get_prompt_config_service", _get_prompt_config_service)
    monkeypatch.setattr(
        catalog_projection,
        "build_agent_prompt_block_catalog",
        _build_agent_prompt_block_catalog,
    )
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
    monkeypatch.setattr(chat_preparation_endpoints, "automatic_knowledge_search", _automatic_knowledge_search)
    monkeypatch.setattr(prompts_endpoints, "build_llm_input_with_context_tags", _build_llm_input_with_context_tags)

    async def _load_prompt_configs(user_id: str) -> dict[str, dict[str, Any]]:
        return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)

    monkeypatch.setattr(prompts_endpoints, "build_request_context", _build_request_context)
    monkeypatch.setattr(prompts_endpoints, "fetch_user_profile", _fetch_user_profile)
    monkeypatch.setattr(prompts_endpoints, "load_user_settings", _load_user_settings)
    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "set_resolved_request_tool_context", _set_request_tool_context)
    monkeypatch.setattr(prompts_endpoints, "resolve_entities", _resolve_entities)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_artifacts", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoints, "list_knowledge_bases", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        prompts_endpoints,
        "route_configured_registered_prompt_blocks",
        _route_configured_registered_prompt_blocks,
    )
    recall_archival_mock = AsyncMock(return_value=AutoRecallOutcome(()))
    monkeypatch.setattr(prompts_endpoints, "auto_recall_archival_memory", recall_archival_mock)
    recall_conversations_mock = AsyncMock(return_value=AutoRecallOutcome(()))
    monkeypatch.setattr(prompts_endpoints, "auto_recall_conversations", recall_conversations_mock)

    async def resolved_preview_model(_tenant_id, model, **_kwargs):
        return SimpleNamespace(
            model=model if model is not None else "openai/gpt-5.4", policy=SimpleNamespace(mode="platform")
        )

    monkeypatch.setattr(Agent, "bind_runtime_artifact_types", FakeAgent.bind_runtime_artifact_types)
    monkeypatch.setattr(prompts_endpoints, "resolve_tenant_model", resolved_preview_model)
    monkeypatch.setattr(prompts_endpoints, "count_local_tokens", lambda **_kwargs: 321)
    app_dependency_overrides[get_current_user] = _current_user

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


async def _request(method: str, path: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("Authorization", "Bearer test-token")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kwargs)


DEFAULT_COMPOSITION = ["role", "communication", "catalog_context", "optional_context"]


async def test_agent_prompt_blocks_returns_catalog_and_composition(prompt_api_harness):
    resp = await _request("GET", f"/api/v1/agents/{prompt_api_harness['agent_id']}/prompt-blocks")
    assert resp.status_code == 200, resp.text

    data = resp.json()
    assert data["prompt_block_ids"] == DEFAULT_COMPOSITION
    assert data["effective_prompt_block_ids"] == DEFAULT_COMPOSITION
    assert data["revision"] == 1
    assert data["available_categories"] == ["capabilities", "context", "core"]
    assert [block["id"] for block in data["blocks"]] == DEFAULT_COMPOSITION
    assert data["blocks"][0]["label"] == "PromptAgent Role"
    assert "block_ids" not in data
    for block in data["blocks"]:
        assert {key: block[key] for key in ("owner_scope", "can_manage", "revision")} == {
            "owner_scope": None,
            "can_manage": False,
            "revision": None,
        }
        assert "target_agents" not in block
    catalog_schema = app.openapi()["components"]["schemas"]["PromptBlockCatalogItem"]
    assert {"owner_scope", "can_manage", "revision"} <= set(catalog_schema["required"])
    assert "target_agents" not in catalog_schema["properties"]

    missing = await _request("GET", f"/api/v1/agents/{prompt_api_harness['missing_agent_id']}/prompt-blocks")
    assert missing.status_code == 404
    assert missing.json()["code"] == "agent_not_found"


async def test_agent_prompt_blocks_round_trip(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    current = (await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")).json()
    save_resp = await _request(
        "PUT",
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["communication", "role"],
            "expected_revision": current["revision"],
            "expected_catalog_revision": current["catalog_revision"],
        },
    )
    assert save_resp.status_code == 200, save_resp.text
    saved = save_resp.json()
    assert saved["prompt_block_ids"] == ["communication", "role"]
    assert saved["revision"] == 2
    assert [block["id"] for block in saved["blocks"]] == DEFAULT_COMPOSITION

    stale_catalog = await _request(
        "PUT",
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role"],
            "expected_revision": saved["revision"],
            "expected_catalog_revision": "a" * 64,
        },
    )
    assert stale_catalog.status_code == 409
    assert stale_catalog.json()["code"] == "prompt_catalog_revision_conflict"
    assert stale_catalog.json()["details"]["catalog_revision"] == saved["catalog_revision"]

    refreshed = await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")
    assert refreshed.json()["prompt_block_ids"] == ["communication", "role"]
    assert refreshed.json()["effective_prompt_block_ids"] == ["communication", "role"]


async def test_agent_prompt_blocks_put_maps_revision_conflict(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    current = (await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")).json()

    async def _conflict(**_kwargs: Any) -> None:
        raise PromptConfigRevisionConflict(4, resource_id=agent_id)

    monkeypatch.setattr(prompt_api_harness["prompt_config_service"], "publish_tenant_prompt_config", _conflict)
    response = await _request(
        "PUT",
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role"],
            "expected_revision": current["revision"],
            "expected_catalog_revision": current["catalog_revision"],
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "prompt_config_revision_conflict"
    assert response.json()["details"]["current_revision"] == 4


async def test_agent_prompt_blocks_put_rejects_retired_and_malformed_fields(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    base = {"expected_revision": 1, "expected_catalog_revision": "a" * 64}

    for body in (
        {**base, "block_ids": ["role"]},
        {**base, "prompt_block_ids": ["role"], "custom_instructions": " Agent save "},
        {**base, "prompt_block_ids": [" role ", "catalog_context", "catalog_context"]},
    ):
        response = await _request("PUT", f"/api/v1/agents/{agent_id}/prompt-blocks", json=body)
        assert response.status_code == 422, body
    assert prompt_api_harness["prompt_config_service"].publish_calls == []


async def test_agent_snapshot_ignores_later_disabled_static_override(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_db_prompt_blocks(
        _agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_unavailable: bool = False,
        include_all_dynamic_overrides: bool = True,
    ) -> list[dict[str, Any]]:
        del owner_agent_id, include_unavailable, include_all_dynamic_overrides
        return [
            prompt_block_row("role", body="Retired shared role", available=False),
            prompt_block_row("role", body="Creation-time role", owner_agent_id=agent_id),
        ]

    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", _load_db_prompt_blocks)

    resp = await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["prompt_block_ids"] == DEFAULT_COMPOSITION
    assert [block["id"] for block in data["blocks"]] == DEFAULT_COMPOSITION


async def test_agent_prompt_blocks_use_canonical_agent_id(prompt_api_harness):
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
    initial_resp = await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")
    assert initial_resp.status_code == 200
    assert initial_resp.json()["prompt_block_ids"] == ["communication"]

    save_resp = await _request(
        "PUT",
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role"],
            "expected_revision": initial_resp.json()["revision"],
            "expected_catalog_revision": initial_resp.json()["catalog_revision"],
        },
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["prompt_block_ids"] == ["role"]
    assert prompt_config_service.publish_calls[-1]["agent_id"] == canonical_agent_id


@pytest.fixture
def parentless_prompt_agent(prompt_api_harness, monkeypatch):
    harness = prompt_api_harness
    harness["primary_agent"].sub_agents.clear()
    agents = {
        harness["agent_id"]: SimpleNamespace(name=MAIN_AGENT_NAME),
        harness["subagent_id"]: SimpleNamespace(name="PromptSubAgent"),
    }
    monkeypatch.setattr(
        agent_configuration_service,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(side_effect=agents.get))),
    )
    return harness, agents


@pytest.mark.parametrize("invocation_mode", ["direct", "delegated"])
async def test_parentless_agent_full_preview_uses_its_saved_prompt(parentless_prompt_agent, invocation_mode):
    harness, _ = parentless_prompt_agent
    response = await _request(
        "POST",
        f"/api/v1/agents/{harness['subagent_id']}/prompt-blocks/preview",
        json={"message": "", "invocation_mode": invocation_mode},
    )
    assert response.status_code == 200, response.text
    assert "PromptSubAgent base prompt" in response.json()["system_prompt"]
    assert "blocks=role,communication,catalog_context,optional_context" in response.json()["system_prompt"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/prompt-blocks", None),
        (
            "PUT",
            "/prompt-blocks",
            {"prompt_block_ids": [], "expected_revision": 1, "expected_catalog_revision": "a" * 64},
        ),
        ("POST", "/prompt-blocks/preview", {"message": "Preview"}),
    ],
)
async def test_parentless_prompt_routes_require_the_agents_creator_or_an_admin(
    app_dependency_overrides, parentless_prompt_agent, method, path, body
):
    harness, _ = parentless_prompt_agent

    async def ordinary_user():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|ordinary-user"),
            email="ordinary@example.com",
            tenant_name="test-tenant",
            name="Ordinary User",
            token_scopes=(),
        )

    app_dependency_overrides[get_current_user] = ordinary_user
    response = await _request(
        method,
        f"/api/v1/agents/{harness['subagent_id']}{path}",
        **({"json": body} if body is not None else {}),
    )
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "agent_configuration_forbidden"
    assert harness["prompt_config_service"].publish_calls == []


@pytest.mark.parametrize("parentless", [False, True])
async def test_subagent_prompt_blocks_and_missing_paths(prompt_api_harness, request, parentless):
    if parentless:
        request.getfixturevalue("parentless_prompt_agent")
    subagent_id = prompt_api_harness["subagent_id"]

    sub_blocks = await _request("GET", f"/api/v1/agents/{subagent_id}/prompt-blocks")
    assert sub_blocks.status_code == 200
    sub_data = sub_blocks.json()
    assert sub_data["prompt_block_ids"] == DEFAULT_COMPOSITION
    assert sub_data["blocks"][0]["label"] == "PromptSubAgent Role"

    save_resp = await _request(
        "PUT",
        f"/api/v1/agents/{subagent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role"],
            "expected_revision": sub_data["revision"],
            "expected_catalog_revision": sub_data["catalog_revision"],
        },
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["prompt_block_ids"] == ["role"]

    missing_id = prompt_api_harness["missing_subagent_id"]
    for method, path in (("GET", "/prompt-blocks"), ("POST", "/prompt-blocks/preview")):
        missing = await _request(
            method, f"/api/v1/agents/{missing_id}{path}", **({"json": {}} if method == "POST" else {})
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "agent_not_found"


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("search_failed", "Selected knowledge bases could not be searched for this turn."),
        ("load_failed", "Some knowledge bases could not be loaded for this turn."),
    ],
)
async def test_preview_reports_a_knowledge_base_failure_as_chat_does(prompt_api_harness, monkeypatch, outcome, reason):
    """Fails when a KB search or load failure fails the whole preview, or is dropped instead of appearing in the
    preview's unavailable sections and in the user turn the model would see."""
    agent_id = prompt_api_harness["agent_id"]
    prompt_api_harness["primary_agent"].config.retrieval_mode = "both"

    async def failing_search(**_kwargs):
        if outcome == "search_failed":
            raise RuntimeError("vector store unavailable")
        failure = KnowledgeBaseLoadFailure(kb_id="kb-1", kb_name="KB", error_type="RuntimeError", message="down")
        return AutomaticKnowledgeSearch(None, (failure,))

    monkeypatch.setattr(chat_preparation_endpoints, "automatic_knowledge_search", failing_search)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"message": "Hello there", "knowledge_bases": ["kb-1"]},
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["unavailable_sections"] == [{"section": "knowledge_bases", "reason": reason}]
    assert any("<context_loading_warnings>" in json.dumps(message) for message in data["messages"])


@pytest.mark.parametrize("mode,search_count", [("both", 1), ("automatic", 1), ("tool_calls", 0)])
async def test_full_prompt_preview_is_deterministic(prompt_api_harness, mode, search_count):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    agent.config.retrieval_mode = "both"
    agent.config.retrieval_mode = mode

    captures = prompt_api_harness["captures"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    await prompt_config_service.upsert_user_prompt_config(
        agent_id=agent_id,
        user_id=canonical_test_user_id("auth0|prompt-test-user"),
        static_block_ids=["role"],
        dynamic_block_ids=[],
    )

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
    assert len(captures["kb_calls"]) == search_count
    assert f"Hello there [kb={search_count}] [files=1] [entities=0]" in data["messages"][-1]["content"]
    assert "<turn_context>" in data["messages"][-1]["content"]

    assert captures["attachment_calls"][0] == {"file_id": TEST_ATTACHMENT_ID, "tenant": "test-tenant"}
    if search_count:
        assert captures["kb_calls"][0]["kb_ids"] == ["kb-1"]
    assert captures["vision_calls"][0]["text"] == f"Hello there [kb={search_count}] [files=1] [entities=0]"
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

        def _build_system_messages(self, *, request_context: RuntimeContext | None, **kwargs) -> list[dict[str, Any]]:
            self.last_preview_context = request_context.copy() if request_context is not None else None
            return super()._build_system_messages(request_context=request_context, **kwargs)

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
    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _load_no_prompt_configs)
    observed_personalization: list[dict[str, str] | None] = []

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        observed_personalization.append(get_personalization())
        return {}, []

    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    for mode in ("direct", "delegated"):
        response = await _request(
            "POST",
            f"/api/v1/agents/{PRIMARY_AGENT_ID}/prompt-blocks/preview",
            json={"invocation_mode": mode},
        )
        assert response.status_code == 200
        assert response.json()["invocation_mode"] == mode
        assert response.json()["unavailable_sections"] == []
        assert f'<agent_invocation mode="{mode}">' in response.json()["system_prompt"]
        assert observed_personalization[-1] == (
            {"aboutUser": "Prompt Tester", "nickname": "", "role": "", "location": ""} if mode == "direct" else None
        )
        assert agent.last_preview_context is not None
        execution_messages = Agent._build_system_messages(agent, request_context=agent.last_preview_context)
        assert response.json()["system_prompt"] == "\n\n".join(
            str(message["content"]) for message in execution_messages if message["role"].value == "system"
        )

    legacy_default = await _request("POST", f"/api/v1/agents/{PRIMARY_AGENT_ID}/prompt-blocks/preview", json={})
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
        f"/api/v1/agents/{prompt_api_harness['agent_id']}/prompt-blocks/preview",
        json={
            "invocation_mode": "direct",
            "prompt_config": {"prompt_block_ids": ["catalog_context"], "block_mutations": []},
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

    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    response = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "prompt_configuration_invalid"
    assert "crm_user_summary" in response.json()["details"]["error"]


async def test_full_prompt_preview_maps_saved_runtime_value_error_to_conflict(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_stale_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {agent_id: {"block_ids": ["crm_context"]}}

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        raise ValueError("invalid saved runtime block")

    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)

    response = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "prompt_configuration_invalid"
    assert response.json()["details"]["error"] == "invalid saved runtime block"


async def test_full_prompt_preview_maps_saved_projection_value_error_to_conflict(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]

    async def _load_stale_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {agent_id: {"block_ids": ["crm_context"]}}

    async def _build_registered_prompt_blocks(_agent_name: str, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {}, []

    def _raise_projection_error(*_args: Any, **_kwargs: Any) -> list[str]:
        raise ValueError("invalid saved prompt composition")

    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _load_stale_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "project_prompt_block_ids", _raise_projection_error)

    response = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"invocation_mode": "direct"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "prompt_configuration_invalid"
    assert response.json()["details"]["error"] == "invalid saved prompt composition"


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
        "prompt_config": {"prompt_block_ids": block_ids, "block_mutations": block_mutations or []},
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

    response = await _request("POST", "/api/v1/agents/preview", json=payload)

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


@pytest.mark.parametrize("preview_kind", ["prospective", "agent", "sub_agent"])
@pytest.mark.parametrize("invocation_mode", ["direct", "delegated"])
@pytest.mark.parametrize("automatic", [False, True])
async def test_full_preview_renders_staged_resource_assignments(
    prompt_api_harness, monkeypatch, request, preview_kind, invocation_mode, automatic
):
    from framework.context.tool_context import get_skills, get_tools
    from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry
    from framework.prompts.db_blocks import build_registered_prompt_blocks

    saved_resource_reads = []

    async def _load_saved_resource_catalog():
        saved_resource_reads.append("saved catalog read")
        return "Saved resource catalog"

    async def _render_draft_scope():
        return json.dumps({"skill_ids": get_skills(), "tool_names": sorted(get_tools())})

    registrations = [
        PromptBlockRegistration(name="catalog_context", builder=_render_draft_scope, configurable=True, no_cache=True),
        *(
            PromptBlockRegistration(name=name, builder=_load_saved_resource_catalog, configurable=True, no_cache=True)
            for name in ("available_skills", "available_artifacts", "available_knowledge_bases")
        ),
    ]
    # The endpoint, the catalog and the agent's prompt mixin all render from the one process registry.
    saved_blocks = prompt_block_registry.snapshot()
    prompt_block_registry.restore({registration.name: registration for registration in registrations})
    request.addfinalizer(lambda: prompt_block_registry.restore(saved_blocks))
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", build_registered_prompt_blocks)
    monkeypatch.setattr(
        prompts_endpoints,
        "load_prompt_configs",
        AsyncMock(side_effect=AssertionError("An explicit draft must not reload saved prompt configuration")),
    )
    tool_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    skill_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    artifact_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    tools = [
        ToolData(
            is_public=True,
            id=tool_ids[0],
            name="load_skill",
            description="Load a selected skill.",
            function_code="export function load_skill(skill_name) {\n  return skill_name;\n}\n",
            configuration={"secure_execution": False, "sandbox_mode": "sugarbun", "export_name": "load_skill"},
        ),
        ToolData(
            is_public=True,
            id=tool_ids[1],
            name="retrieval",
            description="Search selected knowledge bases.",
            function_code="export function retrieval(query) {\n  return query;\n}\n",
            configuration={"secure_execution": False, "sandbox_mode": "sugarbun", "export_name": "retrieval"},
        ),
    ]
    skills = [
        build_skill(id=skill_ids[0], name="research", description="Research guidance.", body="Research."),
        build_skill(id=skill_ids[1], name="writing", description="Writing guidance.", body="Write."),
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
        )
    ]
    knowledge_bases = [KnowledgeBaseCatalogEntry(id=kb_id, name="Product Docs", description="Product documentation.")]
    tool_loader = AsyncMock(return_value=tools)
    skill_loader = AsyncMock(return_value=skills)
    artifact_loader = AsyncMock(return_value=artifacts)
    kb_loader = AsyncMock(return_value=knowledge_bases)
    monkeypatch.setattr(prompts_endpoints.ToolService, "list_tools_by_ids", tool_loader)
    monkeypatch.setattr(
        prompts_endpoints.ToolService,
        "list_tools_by_names",
        AsyncMock(side_effect=lambda names: [tool for tool in tools if tool.name in names]),
    )
    monkeypatch.setattr(prompts_endpoints, "list_skills", skill_loader)
    monkeypatch.setattr(prompts_endpoints, "list_artifacts", artifact_loader)
    monkeypatch.setattr(prompts_endpoints, "list_knowledge_bases", kb_loader)
    payload = _prospective_payload(
        ["available_skills", "available_artifacts", "available_knowledge_bases", "catalog_context"],
        invocation_mode=invocation_mode,
    ) | {
        "tool_ids": tool_ids,
        "skill_ids": skill_ids,
        "artifact_type_ids": [artifact_id],
        "knowledge_base_ids": [kb_id],
        "retrieval_mode": "both" if automatic else "tool_calls",
        "kb_retrieval_options": {
            "limit": 3,
            "neighboring_chunks_count": 2,
            "query_count": 4,
            "search_type": "keyword",
            "enable_query_rewrite": True,
        },
    }

    saved = None
    if preview_kind == "prospective":
        path = "/api/v1/agents/preview"
    else:
        saved_type = SubAgent if preview_kind == "sub_agent" else Agent
        agent_id = prompt_api_harness["subagent_id"] if preview_kind == "sub_agent" else prompt_api_harness["agent_id"]
        saved = saved_type(
            name="SavedAgent", memory_policy=MemoryPolicy(), retrieval_mode="tool_calls" if automatic else "both"
        )
        saved._db_agent_id = agent_id
        saved_config = saved.config.model_dump()
        monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=saved))
        payload = {
            "agent_draft": {
                key: value for key, value in payload.items() if key not in ("prompt_config", "invocation_mode")
            },
            "prompt_config": payload["prompt_config"],
            "invocation_mode": invocation_mode,
        }
        path = (
            f"/api/v1/agents/{agent_id}/prompt-blocks/preview"
            if preview_kind == "sub_agent"
            else f"/api/v1/agents/{agent_id}/prompt-blocks/preview"
        )
    payload["message"] = "Product documentation question"
    response = await _request("POST", path, json=payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["unavailable_sections"] == []
    assert body["invocation_mode"] == invocation_mode
    assert saved_resource_reads == []
    kb_calls = prompt_api_harness["captures"]["kb_calls"]
    if automatic:
        assert len(kb_calls) == 1
        assert kb_calls[0]["kb_ids"] == [kb_id]
        assert kb_calls[0]["limit"] == 3
        assert kb_calls[0]["neighbors"] == 2
        assert kb_calls[0]["enable_query_rewrite"] is True
        assert kb_calls[0]["search_type"] == "keyword"
        assert kb_calls[0]["query_variant_count"] == 3
    else:
        assert kb_calls == []
    rendered = {block["block_id"]: block["body"] for block in body["rendered_blocks"]}
    assert (
        json.dumps({"skill_ids": skill_ids, "tool_names": ["load_skill", "retrieval"]}) in rendered["catalog_context"]
    )
    assert "<name>research</name>" in body["system_prompt"]
    assert "<name>writing</name>" in body["system_prompt"]
    assert "<name>report</name>" in body["system_prompt"]
    assert "<name>Product Docs</name>" in body["system_prompt"]
    tool_loader.assert_awaited_once_with(tool_ids)
    skill_loader.assert_awaited_once()
    artifact_loader.assert_awaited_once()
    kb_loader.assert_awaited_once()
    assert prompt_api_harness["prompt_config_service"].publish_calls == []
    if invocation_mode == "direct" and not automatic and preview_kind in {"prospective", "agent"}:
        # New draft omission uses the new default; editing omission preserves the saved policy.
        omitted_payload = deepcopy(payload)
        definition = omitted_payload if preview_kind == "prospective" else omitted_payload["agent_draft"]
        del definition["retrieval_mode"]
        searches_before = len(kb_calls)
        omitted_response = await _request("POST", path, json=omitted_payload)
        assert omitted_response.status_code == 200, omitted_response.text
        assert len(kb_calls) - searches_before == (0 if preview_kind == "prospective" else 1)
    searches_before_clearing = len(kb_calls)
    if saved is not None:
        assert saved.config.model_dump() == saved_config
        assert saved.resolve_selected_tool_names(None) == set()
        cleared_payload = deepcopy(payload)
        for field in ("tool_ids", "knowledge_base_ids", "skill_ids", "artifact_type_ids"):
            cleared_payload["agent_draft"][field] = []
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
        assert saved_resource_reads == []
        assert saved.config.model_dump() == saved_config
        assert saved.resolve_selected_tool_names(None) == set()
        assert len(prompt_api_harness["captures"]["kb_calls"]) == searches_before_clearing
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
        f"/api/v1/agents/{prompt_api_harness['agent_id']}/prompt-blocks/preview",
        json={"agent_draft": draft | draft_fields},
    )
    assert response.status_code == 422, response.text
    assert response.json()["details"]["errors"][0]["loc"] == ["body", "agent_draft", error_field]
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
        (_prospective_payload(["cross_tenant_or_unknown"]), 422),
        (_prospective_payload([]) | {"tool_ids": ["not-a-uuid"]}, 422),
    ],
)
async def test_prospective_full_preview_rejects_invalid_contract(prompt_api_harness, payload, expected_status):
    response = await _request("POST", "/api/v1/agents/preview", json=payload)

    assert response.status_code == expected_status


async def test_prospective_full_preview_requires_a_signed_in_user(app_dependency_overrides, prompt_api_harness):
    async def _machine() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id="prompt-preview-machine",
            tenant_name="test-tenant",
            principal_type="machine",
            token_scopes=(),
        )

    app_dependency_overrides[get_current_user] = _machine
    response = await _request(
        "POST",
        "/api/v1/agents/preview",
        json=_prospective_payload([]),
    )

    assert response.status_code == 403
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
    recall_archival.return_value = AutoRecallOutcome(
        (
            MemoryRecallMatch(
                id="memory-default",
                content="Persisted recall default was applied.",
                score=0.9,
                scope="user",
                agent_id=None,
                kind="archival",
                updated_at="2026-07-01T00:00:00",
            ),
        )
    )

    response = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"message": "What should I remember?"},
    )

    assert response.status_code == 200
    assert "Persisted recall default was applied." in response.json()["messages"][-1]["content"]
    recall_archival.assert_awaited_once()
    policy = recall_archival.await_args.kwargs["memory_policy"]
    assert policy.archival_auto_recall is True
    assert policy.conversation_auto_recall is False
    assert prompt_api_harness["primary_agent"].system_message_requests[0].memory_policy == policy


async def test_full_prompt_preview_loads_configs_before_pre_gather_tasks(prompt_api_harness, monkeypatch):
    agent_id = prompt_api_harness["agent_id"]
    request_id = RealTestDataFactory.create_unique_id("request")
    attachment_mock = AsyncMock(return_value=[])

    async def _failing_load_prompt_configs(_user_id: str) -> dict[str, dict[str, Any]]:
        raise PromptConfigReadTimeout

    monkeypatch.setattr(prompts_endpoints, "load_prompt_configs", _failing_load_prompt_configs)
    monkeypatch.setattr(prompts_endpoints, "gather_authorized_attachment_contents", attachment_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={
            "message": "Hello there",
            "attachment_ids": [TEST_ATTACHMENT_ID],
            "knowledge_bases": ["kb-1"],
        },
        headers={"X-Request-ID": request_id},
    )

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert resp.json() == {
        "details": None,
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

    async def _gather_image_attachment(
        attachment_ids: list[str] | None,
        _current_user: AuthenticatedPrincipal,
    ) -> list[dict[str, Any]]:
        return [
            {
                "metadata": {
                    "file_id": attachment_ids[0],
                    "original_name": f"{attachment_ids[0]}.png",
                    "file_type": ".PNG",
                    "processing_status": "ready",
                    "processing_error": None,
                    "content_preview_truncated": False,
                },
                "content": {"text": "image-bytes", "summary": ""},
            }
        ]

    monkeypatch.setattr(prompts_endpoints, "gather_authorized_attachment_contents", _gather_image_attachment)
    vision_requests: list[tuple[str, str | None]] = []

    async def _resolve_vision_model(tenant_id: str, model: str | None) -> str:
        vision_requests.append((tenant_id, model))
        return "anthropic/claude-sonnet-4-6"

    monkeypatch.setattr(prompts_endpoints, "resolve_vision_model", _resolve_vision_model)
    resolved_models: list[str] = []

    async def _resolve_attachment_images(messages, *, model: str):
        resolved_models.append(model)
        return messages

    monkeypatch.setattr(prompts_endpoints, "resolve_attachment_images", _resolve_attachment_images)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={
            "message": "Describe this",
            "attachment_ids": [TEST_IMAGE_ATTACHMENT_ID],
            "model": "xai/grok-4.20",
        },
    )

    assert resp.status_code == 200
    assert [model for _tenant, model in vision_requests] == ["xai/grok-4.20"]
    assert resolved_models == ["anthropic/claude-sonnet-4-6"]


@pytest.mark.parametrize("message", ["", "Hello there"])
@pytest.mark.parametrize("subagent", [False, True])
async def test_full_prompt_preview_routes_database_defined_dynamic_block(
    prompt_api_harness, monkeypatch, message, subagent
):
    from framework.agents.sub_agent import SubAgent
    from framework.prompts.catalog import build_agent_prompt_block_catalog as real_build_agent_prompt_block_catalog
    from framework.prompts.runtime_blocks import route_configured_registered_prompt_blocks as real_route_configured

    agent_id = prompt_api_harness["subagent_id" if subagent else "agent_id"]
    saved = (SubAgent if subagent else Agent)(name="PromptAgent", memory_policy=MemoryPolicy())
    saved._db_agent_id = agent_id
    monkeypatch.setattr(prompts_endpoints, "get_agent_by_id", AsyncMock(return_value=saved))
    database_block = prompt_block_row(
        "browser_turn_context",
        type="dynamic",
        description="Browser context",
        body="<browser_turn_context>current page</browser_turn_context>",
        message="user",
        mode="real_time",
        scope="turn",
        order=50,
        owner_agent_id=agent_id,
    )

    async def _load_db_prompt_blocks(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [database_block]

    async def _build_registered_prompt_blocks(*_args: Any, **_kwargs: Any) -> tuple[dict[str, str], list[Any]]:
        return {}, [database_block]

    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(catalog_projection, "build_agent_prompt_block_catalog", real_build_agent_prompt_block_catalog)
    monkeypatch.setattr(prompts_endpoints, "build_registered_prompt_blocks", _build_registered_prompt_blocks)
    monkeypatch.setattr(prompts_endpoints, "route_configured_registered_prompt_blocks", real_route_configured)
    prompt_api_harness["prompt_config_service"]._default_configs[agent_id] = {
        "block_ids": [database_block.name],
        "revision": 1,
        "configuration_source": "tenant_custom",
        "updated_at": datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc),
    }

    resp = await _request("POST", f"/api/v1/agents/{agent_id}/prompt-blocks/preview", json={"message": message})

    assert resp.status_code == 200, resp.text
    assert resp.json()["messages"][-1]["content"].count(database_block.body) == 1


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
        http_request=None,
        resolve_default_catalog: bool = False,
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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

    monkeypatch.setattr(prompts_endpoints, "count_local_tokens", token_counter)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={"message": "Hello there"},
    )

    assert resp.status_code == 200
    assert agent.system_message_requests[0].context_snapshots == {
        agent_id: {},
        agent.name: {},
    }


@pytest.mark.parametrize("automatic", [False, True])
async def test_full_prompt_preview_uses_agent_scoped_kbs(prompt_api_harness, monkeypatch, automatic):
    prompt_api_harness["primary_agent"].config.retrieval_mode = "both" if automatic else "tool_calls"
    agent_id = prompt_api_harness["agent_id"]
    captures = prompt_api_harness["captures"]

    async def _resolve_requested_agent_knowledge_base_scope(
        *,
        agent_db_id: str | None,
        agent_name: str,
        requested_kb_ids: list[str] | None,
        current_user: AuthenticatedPrincipal,
        http_request=None,
        resolve_default_catalog: bool = False,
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={
            "message": "Hello there",
            "knowledge_bases": ["kb-1", "kb-2", "kb-3"],
        },
    )

    assert resp.status_code == 200
    if automatic:
        assert captures["kb_calls"][0]["kb_ids"] == ["kb-1", "kb-3"]
    else:
        assert captures["kb_calls"] == []


async def test_full_prompt_preview_auto_memory_policy_injects_archival_memory(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]
    agent = prompt_api_harness["primary_agent"]
    recall_archival = prompt_api_harness["recall_archival"]
    recall_archival.return_value = AutoRecallOutcome(
        (
            MemoryRecallMatch(
                id="memory-acme",
                content="Acme renewal: CFO wants options by May 12.",
                score=0.9,
                scope="user",
                agent_id=None,
                kind="archival",
                updated_at="2026-07-01T00:00:00",
            ),
        )
    )

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
    assert agent.system_message_requests[0].memory_policy.archival_auto_recall is True


async def test_full_prompt_preview_skips_conversation_recall_by_default(prompt_api_harness):
    """No memory policy on the request → preview schedules neither recall coroutine."""
    agent_id = prompt_api_harness["agent_id"]
    recall_conversations = prompt_api_harness["recall_conversations"]
    recall_archival = prompt_api_harness["recall_archival"]

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
    recall_conversations.return_value = AutoRecallOutcome((match_sentinel,))

    rendered_body = (
        '[Conversation] title="Renewal chat" id="conv_abc" created_at="" updated_at=""\n'
        "[seq:11 | User] When does Acme renewal close?\n"
        "[seq:12 | Assistant] It closes Q3 this year."
    )
    render_mock = AsyncMock(return_value=rendered_body)
    monkeypatch.setattr(prompts_endpoints, "format_conversation_recall_best_effort", render_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
    assert agent.system_message_requests[0].memory_policy.conversation_auto_recall is True


async def test_full_prompt_preview_injects_both_archival_and_past_conversations(prompt_api_harness, monkeypatch):
    """Both flags on with matches in both stores → both named blocks appear."""
    agent_id = prompt_api_harness["agent_id"]
    recall_archival = prompt_api_harness["recall_archival"]
    recall_archival.return_value = AutoRecallOutcome(
        (
            MemoryRecallMatch(
                id="memory-acme",
                content="Acme renewal closes 2026-09-30.",
                score=0.9,
                scope="user",
                agent_id=None,
                kind="archival",
                updated_at="2026-07-01T00:00:00",
            ),
        )
    )
    recall_conversations = prompt_api_harness["recall_conversations"]
    recall_conversations.return_value = AutoRecallOutcome((object(),))

    rendered_body = (
        '[Conversation] title="Renewal chat" id="conv_xyz" created_at="" updated_at=""\n'
        "[seq:5 | User] What's the latest on Acme?"
    )
    render_mock = AsyncMock(return_value=rendered_body)
    monkeypatch.setattr(prompts_endpoints, "format_conversation_recall_best_effort", render_mock)

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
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

    config_resp = await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")
    assert config_resp.status_code == 200
    catalog_revision = config_resp.json()["catalog_revision"]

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
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role", "communication"],
            "expected_revision": config_resp.json()["revision"],
            "expected_catalog_revision": catalog_revision,
            "block_mutations": [mutation],
        },
    )
    assert first_resp.status_code == 200, first_resp.text

    (publish_call,) = prompt_config_service.publish_calls
    assert publish_call["expected_revision"] == config_resp.json()["revision"]
    assert publish_call["block_mutations"] == [mutation]


async def test_prompt_blocks_put_maps_unprojectable_draft_composition_to_422(prompt_api_harness):
    """A draft whose prompt_block_ids select a block absent from the projected catalog is a client error."""
    agent_id = prompt_api_harness["agent_id"]
    prompt_config_service = prompt_api_harness["prompt_config_service"]

    blocks_resp = await _request("GET", f"/api/v1/agents/{agent_id}/prompt-blocks")
    assert blocks_resp.status_code == 200

    resp = await _request(
        "PUT",
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": ["role", "ghost_block"],
            "expected_revision": 1,
            "expected_catalog_revision": blocks_resp.json()["catalog_revision"],
        },
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "prompt_composition_invalid"
    assert "ghost_block" in resp.json()["details"]["error"]
    assert prompt_config_service.publish_calls == []


async def test_full_prompt_preview_maps_unprojectable_draft_composition_to_422(prompt_api_harness):
    agent_id = prompt_api_harness["agent_id"]

    resp = await _request(
        "POST",
        f"/api/v1/agents/{agent_id}/prompt-blocks/preview",
        json={
            "message": "Preview",
            "prompt_config": {"prompt_block_ids": ["role", "ghost_block"]},
        },
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "prompt_composition_invalid"
    assert "ghost_block" in resp.json()["details"]["error"]


@pytest.mark.parametrize("subagent", [False, True])
async def test_saved_full_preview_uses_draft_identity_preferences_and_blocks_without_publishing(
    prompt_api_harness, monkeypatch, subagent
):
    from framework.agents.sub_agent import SubAgent

    saved = (SubAgent if subagent else Agent)(name="SavedAgent", voice="neutral", style="balanced", verbosity="medium")
    saved._db_agent_id = prompt_api_harness["subagent_id" if subagent else "agent_id"]
    prompt_api_harness["prompt_config_service"]._default_configs[saved._db_agent_id]["block_ids"] = ["role"]
    before = saved.config.model_dump()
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
    target_id = saved._db_agent_id if subagent else prompt_api_harness["agent_id"]
    path = f"/api/v1/agents/{target_id}/prompt-blocks/preview"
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
    assert invalid.json()["details"]["errors"][0]["loc"] == ["body", "agent_draft", "tool_ids"]
    payload["agent_draft"]["tool_ids"] = []
    payload["agent_draft"]["unknown_setting"] = True
    unknown = await _request("POST", path, json=payload)
    assert unknown.status_code == 422
    assert unknown.json()["details"]["errors"][0]["loc"] == ["body", "agent_draft", "unknown_setting"]
    assert unknown.json()["details"]["errors"][0]["type"] == "extra_forbidden"
