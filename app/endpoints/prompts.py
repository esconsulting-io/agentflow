"""An agent's prompt blocks (``API-STANDARD.md`` §3, ordered-list exception).

- ``GET /agents/{agent_id}/prompt-blocks``: the agent's ordered composition, its effective blocks, and the catalog.
- ``PUT /agents/{agent_id}/prompt-blocks``: replace the whole ordered composition (``expected_revision``).
- ``POST /agents/{agent_id}/prompt-blocks/preview``: the outbound LLM messages for a request to the agent.
- ``GET /agents/new-agent-template/prompt-blocks``: the catalog a not-yet-created agent composes from.
- ``POST /agents/preview``: the outbound LLM messages for an agent create draft.

The prompt block library is ``app/endpoints/prompt_blocks.py``. Errors are ``ApiError`` bodies.
"""

import asyncio
from collections.abc import Sequence
import contextlib
from dataclasses import dataclass
from typing import Annotated, Any, Awaitable, Literal, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials

from app.api_errors import ApiError, api_error_responses
from app.authorization import AGENT_AUTHOR, authorize
from app.endpoints.agent_assignment_routes import (
    AgentIdPath,
    load_configurable_agent_config,
    load_visible_agent_config,
    require_agent_configuration_access,
)
from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.chat_preparation import (
    KnowledgeSearchOutcome,
    auto_recall_warnings,
    context_loading_warning_block,
    search_knowledge_bases_best_effort,
)
from app.endpoints.context_loading_warnings import ContextLoadingWarning
from app.endpoints.knowledge_base_scope import (
    bind_knowledge_base_scope_authority,
    resolve_requested_agent_knowledge_base_scope,
)
from app.endpoints.knowledge_bases.authorization import visible_knowledge_base_ids
from app.endpoints.prompt_block_scope import (
    bind_prompt_block_scope,
    prompt_block_scope_invalid,
    prompt_block_scope_unavailable,
)
from app.endpoints.request_context import set_resolved_request_tool_context
from app.endpoints.shared import (
    AgentPromptBlocksResponse,
    AgentPromptBlocksUpdateRequest,
    AgentPromptPreviewDefinition,
    AssignedPromptBlock,
    PromptBlockCatalog,
    PromptBlockCatalogItem,
    ProspectiveSystemPromptPreviewRequest,
    RenderedPromptBlock,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    UnavailablePromptSection,
    _add_memory_recall_to_turn,
    _resolve_agent_db_id,
    get_agent_by_id,
    logger,
    prompt_block_payloads_for_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.agents._turn_tools_mixin import TurnTools
from framework.agents.agent import Agent
from framework.agents.catalog import (
    AgentCatalogEntry,
    agent_catalog_entry,
)
from framework.agents.new_agent_template import new_agent_prompt_catalog
from framework.agents.prompt_composition import load_prompt_configs
from framework.agents.sub_agent import SubAgent
from framework.artifacts import list_artifacts
from framework.catalog.agent_catalog_service import agent_metadata_read_session
from framework.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from framework.context.attached_document import attached_document
from framework.context.entity_resolvers import ContextRefResolution, resolve_entities
from framework.context.system_context import PromptPart
from framework.context.tool_context import (
    set_artifacts,
    set_conversation_id,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_runtime_resources,
    set_skills,
    set_tools,
)
from framework.context_aggregation import build_llm_input_with_context_tags
from framework.conversations.conversation_records import format_conversation_recall_best_effort
from framework.database.base import ConversationRecallMatch, PromptBlockData, PromptBlockDefinition, PromptConfigData
from framework.database.connection import get_database
from framework.database.prompt_block_ownership import PromptBlockOwnershipError
from framework.database.prompt_store import PromptStore
from framework.database.session import DbSession
from framework.error_codes import ErrorCode
from framework.execution.request_preparation import _extract_personalization, build_request_context, fetch_user_profile
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.scoped_runtime import (
    effective_memory_policy,
    merge_runtime_effective_settings,
    runtime_resource_is_enabled,
)
from framework.extensions import RequestUserProfile
from framework.file_inputs.attachment_images import resolve_attachment_images
from framework.file_inputs.user_content import build_user_content
from framework.identity.authorization import principal_can_see_tool, principal_is_tenant_admin
from framework.knowledge.catalog import list_knowledge_bases
from framework.knowledge.kb_retrieval_options import resolve_agent_retrieval_options
from framework.knowledge.runtime_scope import runtime_principal_can_read_owner
from framework.llm.litellm_service import LLMRateLimitExceeded, get_llm_service
from framework.llm.providers.chat import InputTokenCounter
from framework.llm.providers.errors import ProviderRequestNotSent, ProviderTransportError
from framework.llm.providers.selection import chat_adapter_for_model
from framework.llm.tenant_model_policy import TenantModelPolicyError
from framework.llm.tenant_resolution import resolve_tenant_model, resolve_vision_model
from framework.llm.usage_helpers import count_local_tokens
from framework.memory.auto_recall import (
    AutoRecallOutcome,
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from framework.memory.recall import MemoryRecallMatch
from framework.observability.usage_context import set_agent_id, set_agent_name
from framework.plugins.contracts import PluginProviderUnavailableError
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.block_registry import prompt_block_registry, wrap_prompt_block
from framework.prompts.block_selection import registered_prompt_block_overrides
from framework.prompts.catalog import project_prompt_block_ids, prompt_catalog_revision
from framework.prompts.catalog_projection import load_agent_prompt_block_catalog
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import build_registered_prompt_blocks, runtime_db_prompt_blocks
from framework.prompts.errors import PromptBlockEmpty
from framework.prompts.prompt_config_service import (
    PromptConfigReadTimeout,
    PromptConfigRevisionConflict,
    get_prompt_config_service,
)
from framework.prompts.resource_catalogs import (
    render_artifact_catalog,
    render_knowledge_base_catalog,
    render_skill_catalog,
)
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    merge_prompt_block_groups,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
)
from framework.prompts.user_templates import (
    USER_PROMPT_TEMPLATE_INPUTS,
    render_prompt_block_templates,
    render_runtime_prompt_block_bodies,
)
from framework.resource_catalog import RuntimeResourceCatalog
from framework.runtime_resources.composition import runtime_resource_catalog
from framework.security.redaction import exception_log_data
from framework.settings.run_preferences import load_user_settings
from framework.settings.settings_service import get_settings_service
from framework.skills import filter_skills_for_runtime, list_skills
from framework.tools.assigned_catalog import resolve_assigned_tools
from framework.tools.tool_service import ToolService
from framework.utils.async_tasks import cancel_and_drain
from framework.utils.inline_prompt_block import InlinePromptBlock
from framework.utils.json_types import JsonObject
from framework.utils.prompt_errors import PromptBlockContractError
from framework.utils.prompt_validation import validate_prompt_block_ids
from framework.utils.retrieval_mode import RetrievalMode, resolve_retrieval_mode
from framework.vision.file_status import is_ready_vision_file

router = APIRouter(tags=["prompt-blocks"])
_RESOURCE_CATALOG_BLOCK_NAMES = ("available_skills", "available_artifacts", "available_knowledge_bases")
_PREVIEW_ARCHIVAL_RECALL_TIMEOUT = 5.0
_PREVIEW_CONVERSATION_RECALL_TIMEOUT = 5.0
# Bounds the format step (DB-bound conversation rehydrate); search-side
# timeout is _PREVIEW_CONVERSATION_RECALL_TIMEOUT above.
_PREVIEW_FORMAT_CONVERSATION_RECALL_TIMEOUT = 5.0


_AUTHOR_MESSAGE = "A signed-in user is required to compose agent prompts."
PROMPT_BLOCKS_WRITE_GATE = authorize(AGENT_AUTHOR, detail=_AUTHOR_MESSAGE)


async def _require_scoped_prompt_author(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, PROMPT_BLOCKS_WRITE_GATE],
) -> AuthenticatedPrincipal:
    return await bind_prompt_block_scope(request, current_user)


async def _require_scoped_prompt_reader(
    request: Request, current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
) -> AuthenticatedPrincipal:
    return await bind_prompt_block_scope(request, current_user)


# The other routes here compose a new agent or one agent the caller may change (its creator or a tenant admin).
PromptAuthor = Annotated[AuthenticatedPrincipal, Depends(_require_scoped_prompt_author)]
# A tenant admin reads any visible agent's composition; anyone else reads the agents they may change.
PromptReader = Annotated[AuthenticatedPrincipal, Depends(_require_scoped_prompt_reader)]


def _composition_invalid(message: str, exc: Exception) -> ApiError:
    return ApiError(
        status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.PROMPT_COMPOSITION_INVALID, message, {"error": str(exc)}
    )


def _prompt_config_revision_conflict(exc: PromptConfigRevisionConflict, config_key: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PROMPT_CONFIG_REVISION_CONFLICT,
        "The agent's prompt composition changed since it was read.",
        {
            "resource_id": exc.resource_id or config_key,
            "current_revision": exc.current_revision,
            "last_updated": exc.last_updated.isoformat() if exc.last_updated is not None else None,
            "updated_by": exc.updated_by,
        },
    )


def _preview_invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.PROMPT_PREVIEW_INVALID, message)


def _saved_prompt_configuration_invalid(exc: ValueError) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.PROMPT_CONFIGURATION_INVALID,
        "The saved prompt configuration references unavailable blocks. Open Prompt Builder to repair it.",
        {"error": str(exc)},
    )


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _role(agent: Agent | AgentCatalogEntry) -> str | None:
    return validate_agent_execution_role(agent.role)


async def _prompt_catalog(
    agent_name: str,
    agent_id: str | None,
    *,
    role: Any = None,
    rows: Sequence[PromptBlockDefinition] | None = None,
) -> list[PromptBlockCatalogItem]:
    return await load_agent_prompt_block_catalog(agent_name, owner_agent_id=agent_id, role=role, rows=rows)


def _catalog_fields(blocks: list[PromptBlockCatalogItem]) -> dict[str, Any]:
    return {
        "blocks": blocks,
        "available_categories": sorted({block.category for block in blocks}),
        "available_inputs": list(USER_PROMPT_TEMPLATE_INPUTS),
        "catalog_revision": prompt_catalog_revision(blocks),
    }


async def _load_agent(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentCatalogEntry:
    """The active agent ``principal`` may see and change, or ``agent_not_found`` / ``permission_denied``."""
    return agent_catalog_entry(await load_configurable_agent_config(agent_id, principal, session=session))


async def _load_readable_agent(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession
) -> AgentCatalogEntry:
    """The active agent whose composition ``principal`` may read: any visible agent for a tenant admin (runtime
    sessions included), otherwise one the caller may change."""
    config = await load_visible_agent_config(agent_id, principal, session=session)
    if not principal_is_tenant_admin(principal):
        require_agent_configuration_access(principal, config)
    return agent_catalog_entry(config)


async def _read_prompt_state(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> tuple[AgentCatalogEntry, str, PromptConfigData | None, list[PromptBlockData]]:
    """The agent, its config key, saved composition row and prompt block rows, read on one connection."""
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=agent_id, session=session) as session:
        agent = await _load_readable_agent(agent_id, principal, session=session)
        config_key = _resolve_agent_db_id(agent, agent_id)
        saved_row = await PromptStore(db).get_prompt_config(config_key, None, session=session)
        rows = await PromptStore(db).list_prompt_blocks(owner_agent_id=config_key, session=session)
    return agent, config_key, saved_row, rows


async def _load_agent_prompt_blocks(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentPromptBlocksResponse:
    """Read the agent's catalog and saved composition in one consistent read, joining ``session`` when given."""
    agent, config_key, saved_row, rows = await _read_prompt_state(agent_id, principal, session=session)
    # Both projections consume the same durable snapshot after returning the lease.
    catalog = await _prompt_catalog(agent.name, config_key, role=_role(agent), rows=rows)
    if saved_row is None:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.AGENT_PROMPT_SNAPSHOT_MISSING,
            "This agent has no persisted prompt snapshot. Tenant bootstrap must repair it.",
        )
    prompt_config_service = await get_prompt_config_service()
    saved = prompt_config_service.to_runtime_config(saved_row)
    if saved_row.custom_instructions is not None:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.PROMPT_BUILDER_VIRTUAL_CUSTOM_INSTRUCTIONS_UNSUPPORTED,
            "This block-authority configuration contains unsupported virtual custom instructions.",
        )
    prompt_block_ids = validate_prompt_block_ids(saved["block_ids"], field_name="prompt_block_ids")
    try:
        effective_prompt_block_ids = project_prompt_block_ids(catalog, prompt_block_ids)
    except PromptBlockContractError as exc:
        raise _saved_prompt_configuration_invalid(exc) from exc
    return AgentPromptBlocksResponse(
        **_catalog_fields(catalog),
        prompt_block_ids=prompt_block_ids,
        effective_prompt_block_ids=effective_prompt_block_ids,
        revision=saved["revision"],
        configuration_source=saved["configuration_source"],
        last_updated=saved["last_updated"],
    )


async def _publish_prompt_blocks(
    config_key: str,
    agent_name: str,
    request: AgentPromptBlocksUpdateRequest,
    current_user: AuthenticatedPrincipal,
    *,
    role: Any = None,
) -> None:
    catalog = await _prompt_catalog(agent_name, config_key, role=role)
    catalog_revision = prompt_catalog_revision(catalog)
    if request.expected_catalog_revision != catalog_revision:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.PROMPT_CATALOG_REVISION_CONFLICT,
            "The prompt block catalog changed since it was read.",
            {"catalog_revision": catalog_revision},
        )
    prompt_config_service = await get_prompt_config_service()
    block_mutations = [mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations]
    try:
        projected_config, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
            agent_id=config_key,
            agent_name=agent_name,
            role=role,
            block_ids=request.prompt_block_ids,
            block_mutations=block_mutations,
        )
    except (ValueError, PromptBlockContractError) as exc:
        raise _composition_invalid("Invalid prompt block mutation.", exc) from exc
    projected_catalog = await _prompt_catalog(agent_name, config_key, role=role, rows=projected_rows)
    try:
        project_prompt_block_ids(projected_catalog, projected_config["block_ids"])
    except (ValueError, PromptBlockContractError) as exc:
        # E.g. a queued reset removed a baseline-less agent-owned block that
        # prompt_block_ids still selects: a client-composition error, not a server fault.
        raise _composition_invalid("Invalid prompt composition.", exc) from exc
    try:
        persisted_row = await prompt_config_service.publish_tenant_prompt_config(
            agent_id=config_key,
            agent_name=agent_name,
            role=role,
            block_ids=request.prompt_block_ids,
            actor_user_id=current_user.user_id,
            audit_principal=current_user,
            expected_revision=request.expected_revision,
            block_mutations=block_mutations,
        )
        persisted = prompt_config_service.to_runtime_config(persisted_row)
    except PromptBlockOwnershipError:
        raise prompt_block_scope_invalid() from None
    except (ValueError, PromptBlockContractError) as exc:
        raise _composition_invalid("Invalid prompt block mutation.", exc) from exc
    except PromptConfigRevisionConflict as exc:
        raise _prompt_config_revision_conflict(exc, config_key) from exc
    except PluginProviderUnavailableError:
        raise prompt_block_scope_unavailable() from None
    if request.expected_revision == persisted["revision"]:
        return
    mutated_block_ids = [mutation.block_id for mutation in request.block_mutations]
    logger.info(
        "Prompt configuration published",
        event="prompt_configuration.publish",
        data={
            "agent_id": config_key,
            "agent_name": agent_name,
            "user_id": current_user.user_id,
            "tenant_id": current_user.tenant_name,
            "revision": persisted["revision"],
            "mutated_block_ids": mutated_block_ids,
        },
    )


# =============================================================================
# ROUTES
# =============================================================================


@router.get(
    "/agents/new-agent-template/prompt-blocks",
    summary="Get the prompt block catalog for a new agent",
    response_model=PromptBlockCatalog,
    responses=api_error_responses(403),
)
async def get_new_agent_prompt_block_catalog(_current_user: PromptAuthor) -> PromptBlockCatalog:
    """The catalog Prompt Builder composes from before an agent exists.

    The template's ordered ``prompt_block_ids`` are on ``GET /agents/new-agent-template``.
    """
    return PromptBlockCatalog(**_catalog_fields(await new_agent_prompt_catalog()))


@router.get(
    "/agents/{agent_id}/prompt-blocks",
    summary="Get an agent's prompt blocks",
    response_model=AgentPromptBlocksResponse,
    responses=api_error_responses(403, 404, 409),
)
async def get_agent_prompt_blocks(agent_id: AgentIdPath, current_user: PromptReader) -> AgentPromptBlocksResponse:
    """The agent's ordered composition, its effective blocks, and the catalog both were read against."""
    return await _load_agent_prompt_blocks(agent_id, current_user)


@router.put(
    "/agents/{agent_id}/prompt-blocks",
    summary="Replace an agent's ordered prompt blocks",
    response_model=AgentPromptBlocksResponse,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def put_agent_prompt_blocks(
    agent_id: AgentIdPath,
    request: AgentPromptBlocksUpdateRequest,
    current_user: PromptAuthor,
) -> AgentPromptBlocksResponse:
    """Publish the whole ordered composition and its block mutations atomically.

    A ``reset`` block mutation restores one agent-owned block to its shared baseline.
    """
    agent = await _load_agent(agent_id, current_user)
    config_key = _resolve_agent_db_id(agent, agent_id)
    await _publish_prompt_blocks(config_key, agent.name, request, current_user, role=_role(agent))
    return await _load_agent_prompt_blocks(agent_id, current_user)


@router.post(
    "/agents/{agent_id}/prompt-blocks/preview",
    summary="Preview an agent's prompt",
    response_model=SystemPromptPreviewResponse,
    responses=api_error_responses(403, 404, 409, 422, 429, 503),
)
async def preview_agent_prompt(
    agent_id: AgentIdPath,
    request: SystemPromptPreviewRequest,
    http_request: Request,
    current_user: PromptAuthor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> SystemPromptPreviewResponse:
    """The outbound LLM messages for a request to this agent, optionally with a draft composition or definition."""
    await _load_agent(agent_id, current_user)
    agent = await get_agent_by_id(agent_id)
    return await preview_system_prompt_for_agent(
        request,
        id=agent_id,
        agent=agent,
        current_user=current_user,
        user_settings=merge_runtime_effective_settings(await load_user_settings(current_user.user_id), current_user),
        credentials=credentials,
        http_request=http_request,
    )


@router.post(
    "/agents/preview",
    summary="Preview a new agent's prompt",
    response_model=SystemPromptPreviewResponse,
    responses=api_error_responses(403, 422, 429, 503),
)
async def preview_prospective_agent_prompt(
    request: ProspectiveSystemPromptPreviewRequest,
    http_request: Request,
    current_user: PromptAuthor,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> SystemPromptPreviewResponse:
    """Preview a create draft without persisting or borrowing another agent."""
    draft_id = f"prospective:{uuid.uuid4()}"
    user_settings = merge_runtime_effective_settings(await load_user_settings(current_user.user_id), current_user)
    agent, context_blocks = await _build_draft_preview_agent(
        request,
        agent_id=draft_id,
        current_user=current_user,
        memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        chat_search_enabled=user_settings["capabilities"]["chatSearchEnabled"],
        http_request=http_request,
    )
    preview_request = SystemPromptPreviewRequest(
        invocation_mode=request.invocation_mode,
        prompt_config=request.prompt_config,
        message=request.message,
        client_timezone=request.client_timezone,
        token_count_mode=request.token_count_mode,
    )
    return await preview_system_prompt_for_agent(
        preview_request,
        id=draft_id,
        agent=agent,
        current_user=current_user,
        user_settings=user_settings,
        credentials=credentials,
        http_request=http_request,
        prospective_agent=request,
        prospective_context_blocks=context_blocks,
    )


async def _build_draft_preview_agent(
    definition: AgentPromptPreviewDefinition,
    *,
    agent_id: str,
    current_user: AuthenticatedPrincipal,
    memory_enabled: bool,
    chat_search_enabled: bool = False,
    saved_agent: Agent | None = None,
    http_request: Request | None = None,
) -> tuple[Agent, dict[str, str]]:
    """Render the editor definition without changing the saved or cached agent.

    ``memory_enabled`` is the previewing user's memory switch; the prospective catalog omits the memory tools when
    it is off, as that user's runs do.
    """
    db = await get_database()
    preview_tool_ids = definition.tool_ids
    tool_rows = [
        tool
        for tool in await ToolService.list_tools_by_ids(preview_tool_ids)
        if principal_can_see_tool(
            current_user, available=tool.available, is_public=tool.is_public, created_by_user_id=tool.created_by_user_id
        )
    ]
    skills = await list_skills(db=db, scope=definition.skill_ids) if definition.skill_ids else []
    artifacts = await list_artifacts(db=db, scope=definition.artifact_type_ids) if definition.artifact_type_ids else []
    requested_tool_ids = set(definition.tool_ids)
    hidden_requested_tool_ids = [
        tool.id for tool in tool_rows if tool.id in requested_tool_ids and not is_tool_exposed_in_catalog(tool.name)
    ]
    if hidden_requested_tool_ids:
        raise _preview_invalid(f"Selected tool ids are unavailable: {', '.join(hidden_requested_tool_ids)}.")
    artifacts = [artifact for artifact in artifacts if is_artifact_exposed_in_catalog(artifact.name)]
    knowledge_bases = (
        await list_knowledge_bases(db=db, scope=definition.knowledge_base_ids, enforce_read_policy=True)
        if definition.knowledge_base_ids
        else []
    )
    visible_ids = set(await visible_knowledge_base_ids(http_request, current_user, [kb.id for kb in knowledge_bases]))
    knowledge_bases = [
        kb
        for kb in knowledge_bases
        if kb.id in visible_ids
        and runtime_principal_can_read_owner(current_user, kb.owner_scope)
        and runtime_resource_is_enabled(
            current_user,
            resource_type="knowledge_base",
            resource_name=kb.name,
            resource_id=kb.id,
        )
    ]
    selected_resources = (
        ("tool", preview_tool_ids, [tool.id for tool in tool_rows]),
        ("skill", definition.skill_ids, [skill.id for skill in skills]),
        ("artifact", definition.artifact_type_ids, [artifact.id for artifact in artifacts]),
        ("knowledge base", definition.knowledge_base_ids, [knowledge_base.id for knowledge_base in knowledge_bases]),
    )
    for label, requested_ids, available_ids in selected_resources:
        available_id_set = set(available_ids)
        missing_ids = [resource_id for resource_id in requested_ids if resource_id not in available_id_set]
        if missing_ids:
            raise _preview_invalid(f"Selected {label} ids are unavailable: {', '.join(missing_ids)}.")

    resources = await runtime_resource_catalog(
        db=db,
        agent_id=agent_id,
        selected=RuntimeResourceCatalog(
            skills=skills, artifacts=artifacts, tool_names=frozenset(tool.name for tool in tool_rows)
        ),
    )
    skills, artifacts = resources.skills, resources.artifacts
    tool_rows = await ToolService.list_tools_by_names(sorted(resources.tool_names))
    if missing_tools := resources.tool_names - {tool.name for tool in tool_rows}:
        raise _preview_invalid(f"Required tools are unavailable: {', '.join(sorted(missing_tools))}.")

    role = _role(saved_agent) if saved_agent is not None else definition.agent_type
    agent_type = SubAgent if role == "sub_agent" else Agent
    agent = agent_type(
        config=saved_agent.config if saved_agent is not None else None,
        name=definition.name,
        description=definition.description,
        is_system_agent=False,
        voice=definition.voice,
        style=definition.style,
        verbosity=definition.verbosity,
        retrieval_mode=definition.retrieval_mode
        if saved_agent is None or "retrieval_mode" in definition.model_fields_set
        else saved_agent.config.retrieval_mode,
        kb_retrieval_options=definition.kb_retrieval_options,
        memory_policy=definition.memory_policy,
    )
    agent._db_agent_id = agent_id
    if saved_agent is not None:
        agent.register_sub_agents(list(saved_agent.sub_agents.values()))
    loaded_tools, _available = await resolve_assigned_tools(
        definition.name, [tool.name for tool in tool_rows], persisted_tools={tool.name: tool for tool in tool_rows}
    )
    agent.register_tools(loaded_tools)
    loaded_names = {tool.name for tool in loaded_tools}
    # The preview offers each tool's schema as the agent's runs do: without its fixed and system-value arguments.
    agent.tool_manager.apply_catalog_policies(agent_id, [tool for tool in tool_rows if tool.name in loaded_names])
    set_runtime_resources(
        RuntimeResourceCatalog(
            skills=skills,
            artifacts=[
                artifact
                for artifact in artifacts
                if runtime_resource_is_enabled(
                    current_user,
                    resource_type="artifact_type",
                    resource_name=artifact.name,
                    resource_id=artifact.id,
                )
            ],
            tool_names=resources.tool_names,
            unavailable_tool_names=resources.unavailable_tool_names,
        )
    )
    available_tool_names = frozenset(
        agent.resolve_selected_tool_names(
            None, request_context=RuntimeContext(memory_enabled=memory_enabled, chat_search_enabled=chat_search_enabled)
        )
    )
    prospective_context_blocks: dict[str, str] = {}
    if skills and "load_skill" in available_tool_names:
        available_skills = filter_skills_for_runtime(skills, available_tool_names)
        if available_skills:
            prospective_context_blocks["available_skills"] = wrap_prompt_block(
                "available_skills", render_skill_catalog(available_skills)
            )
    if artifacts:
        with contextlib.suppress(PromptBlockEmpty):
            prospective_context_blocks["available_artifacts"] = wrap_prompt_block(
                "available_artifacts", render_artifact_catalog(artifacts)
            )
    if knowledge_bases:
        prospective_context_blocks["available_knowledge_bases"] = wrap_prompt_block(
            "available_knowledge_bases",
            render_knowledge_base_catalog(
                knowledge_bases,
                include_doc_access={"retrieval", "read_kb_document"}.issubset(available_tool_names),
            ),
        )
    return agent, prospective_context_blocks


@dataclass(frozen=True, slots=True)
class RenderedAgentRequest:
    """The outbound LLM request for one agent request, and how its prompt was composed.

    ``messages`` are the system message and the user message. ``system_parts`` are the named parts of the system
    message in order (its content is their texts joined by blank lines). ``user_parts`` are the named prompt blocks
    placed on the user message: ``prefix`` blocks precede the user's text, ``turn_context`` and ``reminder`` blocks
    follow it inside their envelopes. ``tools`` are the function definitions the turn sends.
    """

    agent: Agent
    messages: list[dict[str, Any]]
    system_parts: list[PromptPart]
    user_parts: list[tuple[Literal["prefix", "turn_context", "reminder"], PromptPart]]
    tools: list[dict[str, Any]]
    model: str | None
    file_contents: list[dict[str, Any]]
    kb_warnings: list[ContextLoadingWarning]
    knowledge_base_ids: list[str] | None
    effective_block_ids: list[str]
    catalog: list[PromptBlockCatalogItem]
    prompt_block_overrides: dict[str, PromptBlockDefinition]
    rendered_content_by_id: dict[str, str]
    db_prompt_blocks: list[PromptBlockDefinition]


async def preview_system_prompt_for_agent(
    request: SystemPromptPreviewRequest,
    *,
    id: str,
    agent: Agent,
    current_user: AuthenticatedPrincipal,
    user_settings: JsonObject,
    credentials: HTTPAuthorizationCredentials | None,
    http_request: Request | None = None,
    prospective_agent: AgentPromptPreviewDefinition | None = None,
    prospective_context_blocks: dict[str, str] | None = None,
    is_tenant_admin: bool = True,
) -> SystemPromptPreviewResponse:
    """
    Preview the outbound LLM messages for an agent request.

    ``is_tenant_admin`` is the authority the prompt renders with. The Prompt Builder routes are tenant-admin only; the
    agent MCP ``get_prompt`` tool passes the caller's own authority, so admin-only knowledge bases stay out of a
    non-admin's prompt.

    ``user_settings`` are the previewing user's settings with the principal's scoped runtime settings merged over
    them, as a chat turn reads them, so the preview resolves memory, timezone and personalization as chat does.
    """
    try:
        rendered = await render_agent_request(
            request,
            id=id,
            agent=agent,
            current_user=current_user,
            user_settings=user_settings,
            credentials=credentials,
            http_request=http_request,
            prospective_agent=prospective_agent,
            prospective_context_blocks=prospective_context_blocks,
            is_tenant_admin=is_tenant_admin,
        )
        return await _preview_response(request, rendered, current_user)
    except (ApiError, HTTPException, PromptConfigReadTimeout):
        raise
    except Exception as exc:  # noqa: BLE001 - preview failures should be logged and shaped consistently.
        logger.error(
            f"Error previewing system prompt for agent {id}", event="prompt_preview.system_prompt.failed", exc_info=True
        )
        raise ApiError(
            status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorCode.PROMPT_PREVIEW_FAILED, "Failed to preview the prompt."
        ) from exc


async def render_agent_request(
    request: SystemPromptPreviewRequest,
    *,
    id: str,
    agent: Agent,
    current_user: AuthenticatedPrincipal,
    user_settings: JsonObject,
    credentials: HTTPAuthorizationCredentials | None,
    http_request: Request | None = None,
    prospective_agent: AgentPromptPreviewDefinition | None = None,
    prospective_context_blocks: dict[str, str] | None = None,
    is_tenant_admin: bool = True,
    conversation_id: str | None = None,
) -> RenderedAgentRequest:
    """Render the outbound LLM request for ``request`` to ``agent`` with the builders a chat turn uses.

    A saved agent's tools resolve as a turn resolves them; a draft or prospective definition offers its selected
    tools. Conversation-scoped blocks render for ``conversation_id`` and are omitted without one. Binds the
    request's tool context (agent, conversation, tools, resources, personalization) in the caller's context.
    """
    return await _PromptPreview(
        request=request,
        id=id,
        agent=agent,
        current_user=current_user,
        user_settings=user_settings,
        credentials=credentials,
        http_request=http_request,
        prospective_agent=prospective_agent,
        prospective_context_blocks=prospective_context_blocks,
        is_tenant_admin=is_tenant_admin,
        conversation_id=conversation_id,
    ).execute()


@dataclass(eq=False, repr=False)
class _PromptPreview:
    """Render a single preview with its own draft, context reads and prompt selection."""

    request: SystemPromptPreviewRequest
    id: str
    agent: Agent
    current_user: AuthenticatedPrincipal
    user_settings: JsonObject
    credentials: HTTPAuthorizationCredentials | None
    http_request: Request | None
    prospective_agent: AgentPromptPreviewDefinition | None
    prospective_context_blocks: dict[str, str] | None
    is_tenant_admin: bool
    conversation_id: str | None

    async def execute(self) -> RenderedAgentRequest:
        await self._bind_agent_context()

        await self._resolve_tools()

        await self._gather_context()
        await self._resolve_catalog()

        await self._build_user_message()
        await self._apply_prompt_blocks()

        system_parts: list[PromptPart] = []
        messages = self.agent._build_system_messages(request_context=self.request_context, rendered_parts=system_parts)
        messages.append({"role": "user", "content": self.user_message_content})
        messages = self.agent._inject_runtime_context_into_messages(
            messages=messages,
            request_context=self.request_context,
        )
        user_groups = merge_prompt_block_groups(self.runtime_prompt_groups, self.registered_prompt_groups)
        return RenderedAgentRequest(
            agent=self.agent,
            messages=messages,
            system_parts=system_parts,
            user_parts=[
                *(("prefix", PromptPart(name, text)) for _, name, text in sorted(user_groups.user_prefix_blocks)),
                *(
                    ("turn_context", part)
                    for part in self.agent._build_persisted_runtime_user_context_blocks(self.request_context)
                ),
                *(("reminder", PromptPart(name, text)) for _, name, text in sorted(user_groups.user_reminder_blocks)),
            ],
            tools=(
                self.turn_tools.definitions
                if self.turn_tools is not None
                else self.agent._resolve_selected_tool_definitions(None, request_context=self.request_context)
            ),
            model=self.model,
            file_contents=self.file_contents,
            kb_warnings=self.kb_search.warnings,
            knowledge_base_ids=self.allowed_kb_ids,
            effective_block_ids=self.effective_block_ids,
            catalog=self.preview_catalog,
            prompt_block_overrides=self.prompt_block_overrides,
            rendered_content_by_id=self.rendered_content_by_id,
            db_prompt_blocks=self.db_prompt_blocks,
        )

    async def _bind_agent_context(self) -> None:
        self.memory_enabled = self.user_settings["capabilities"]["memoryEnabled"]
        self.chat_search_enabled = self.user_settings["capabilities"]["chatSearchEnabled"]
        if self.request.agent_draft is not None:
            self.agent, self.prospective_context_blocks = await _build_draft_preview_agent(
                self.request.agent_draft,
                agent_id=_resolve_agent_db_id(self.agent, self.id),
                current_user=self.current_user,
                memory_enabled=self.memory_enabled,
                chat_search_enabled=self.chat_search_enabled,
                saved_agent=self.agent,
                http_request=self.http_request,
            )
        self.preview_definition = self.prospective_agent or self.request.agent_draft
        set_resolved_request_tool_context(
            current_user=self.current_user,
            credentials=self.credentials,
            is_tenant_admin=self.is_tenant_admin,
        )
        set_conversation_id(self.conversation_id)
        await bind_knowledge_base_scope_authority(self.http_request, self.current_user)
        self.settings_service = await get_settings_service()
        self.user_timezone = await self.settings_service.resolve_user_timezone(
            self.current_user.user_id,
            client_timezone=self.request.client_timezone,
            user_settings=self.user_settings,
        )
        self.memory_policy = effective_memory_policy(
            self.agent.config.memory_policy,
            self.request.memory_policy,
            self.current_user,
            memory_enabled=self.memory_enabled,
            chat_search_enabled=self.user_settings["capabilities"]["chatSearchEnabled"],
        )

        personalization_data = _extract_personalization(self.user_settings)
        set_personalization(
            personalization_data if self.request.invocation_mode is AgentInvocationMode.DIRECT else None
        )
        set_memory_policy(self.memory_policy, memory_enabled=self.memory_enabled)

        # Bind agent_id so available_<r>s blocks resolve their junction grants
        # during the gather() below; without it the catalog comes back empty.
        if self.agent._db_agent_id:
            set_agent_id(self.agent._db_agent_id)
        set_agent_name(self.agent.name)
        self.retrieval_mode: RetrievalMode = resolve_retrieval_mode(self.agent.config.retrieval_mode, None)
        self.agent_db_id = _resolve_agent_db_id(self.agent, self.id)

    async def _resolve_tools(self) -> None:
        self.turn_tools: TurnTools | None = None
        if self.preview_definition is not None:
            # A draft preview bound its prospective artifact selection while building the draft agent.
            set_tools(
                self.agent.resolve_selected_tool_names(
                    None,
                    request_context=RuntimeContext(
                        memory_enabled=self.memory_enabled, chat_search_enabled=self.chat_search_enabled
                    ),
                )
            )
            self.allowed_kb_ids = [
                kb_id
                for kb_id in self.preview_definition.knowledge_base_ids
                if runtime_resource_is_enabled(
                    self.current_user,
                    resource_type="knowledge_base",
                    resource_name=kb_id,
                    resource_id=kb_id,
                )
            ]
            set_skills(self.preview_definition.skill_ids)
            set_artifacts(self.preview_definition.artifact_type_ids)
            set_knowledge_bases(self.allowed_kb_ids)
        else:
            self.allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
                agent_db_id=self.agent._db_agent_id,
                agent_name=self.agent.name,
                requested_kb_ids=self.request.knowledge_bases,
                current_user=self.current_user,
                http_request=self.http_request,
                resolve_default_catalog=self.retrieval_mode != "tool_calls",
            )

            if self.request.skills is not None:
                set_skills(self.request.skills)
            if self.request.artifacts is not None:
                set_artifacts(self.request.artifacts)
            if self.allowed_kb_ids is not None:
                set_knowledge_bases(self.allowed_kb_ids)
            # The turn's tools and resource catalogs bind before the prompt blocks build, so gated blocks render
            # exactly as the live prompt does.
            self.turn_tools = await self.agent.resolve_turn_tools(
                None,
                request_context=RuntimeContext(
                    skills=self.request.skills,
                    artifacts=self.request.artifacts,
                    knowledge_bases=self.allowed_kb_ids,
                    memory_enabled=self.memory_enabled,
                    chat_search_enabled=self.chat_search_enabled,
                ),
                response_format=None,
                retrieval_mode=self.retrieval_mode,
            )

    async def _gather_context(self) -> None:
        async def _resolve_context_refs() -> ContextRefResolution:
            if not self.request.context_refs:
                return ContextRefResolution([], [])
            try:
                return await resolve_entities(self.request.context_refs, db=await get_database())
            except Exception as exc:  # noqa: BLE001 - optional preview hydration may fail independently of prompt authoring
                logger.warning(
                    "Context reference resolution failed for preview",
                    event="prompt_preview.context_refs.resolve_failed",
                    data=exception_log_data(exc),
                    exc_info=True,
                )
                return ContextRefResolution([], [])

        self.retrieval_options = resolve_agent_retrieval_options(self.agent.config.kb_retrieval_options, None)

        async def _search_kb() -> KnowledgeSearchOutcome:
            if self.retrieval_mode == "tool_calls" or not self.request.message:
                return KnowledgeSearchOutcome(None, [])
            return await search_knowledge_bases_best_effort(
                self.allowed_kb_ids,
                message=self.request.message,
                model=self.request.model,
                retrieval_options=self.retrieval_options,
                conversation_history_for_rewrite=None,
                failure_label="Knowledge base search for preview",
            )

        self.prompt_configs = (
            {} if self.request.prompt_config is not None else await load_prompt_configs(self.current_user.user_id)
        )
        self.prompt_config = (
            self.prompt_configs.get(self.agent_db_id) if isinstance(self.prompt_configs, dict) else None
        )
        self.is_saved_prompt_config = (
            self.request.prompt_config is None
            and isinstance(self.prompt_config, dict)
            and "block_ids" in self.prompt_config
        )
        self.draft_db_prompt_blocks: list[PromptBlockDefinition] | None = None
        if self.request.prompt_config is not None:
            prompt_config_service = await get_prompt_config_service()
            try:
                (
                    self.prompt_config,
                    self.draft_db_prompt_blocks,
                ) = await prompt_config_service.preview_tenant_prompt_state(
                    agent_id=self.agent_db_id,
                    agent_name=self.agent.name,
                    role=_role(self.agent),
                    block_ids=self.request.prompt_config.prompt_block_ids,
                    block_mutations=[
                        mutation.model_dump(exclude_unset=True)
                        for mutation in self.request.prompt_config.block_mutations
                    ],
                )
            except (ValueError, PromptBlockContractError) as exc:
                raise _composition_invalid("Invalid prompt block mutation.", exc) from exc
            self.prompt_configs = {**self.prompt_configs, self.agent_db_id: self.prompt_config}

        file_contents_task = asyncio.create_task(
            gather_authorized_attachment_contents(self.request.attachment_ids, self.current_user)
        )
        context_refs_task = asyncio.create_task(_resolve_context_refs())
        kb_results_task = asyncio.create_task(_search_kb())
        # Disabled recall types are not scheduled.
        self.archival_recall_task = (
            asyncio.create_task(
                auto_recall_archival_memory(
                    memory_policy=self.memory_policy,
                    user_id=self.current_user.user_id,
                    message=self.request.message,
                    agent_id=self.agent_db_id,
                    timeout_sec=_PREVIEW_ARCHIVAL_RECALL_TIMEOUT,
                    label="prompt_preview archival_recall",
                )
            )
            if self.memory_policy.archival_auto_recall
            else None
        )
        self.conversation_recall_task = (
            asyncio.create_task(
                auto_recall_conversations(
                    memory_policy=self.memory_policy,
                    user_id=self.current_user.user_id,
                    agent_id=self.agent_db_id,
                    query=self.request.message or "",
                    timeout_sec=_PREVIEW_CONVERSATION_RECALL_TIMEOUT,
                    label="prompt_preview conversation_recall",
                )
            )
            if self.memory_policy.conversation_auto_recall
            else None
        )
        user_profile_task = asyncio.create_task(fetch_user_profile())

        # Skipped recalls are absent from the gather; their results are read back
        # from the task handles (below), defaulting to ``None`` when not scheduled.
        recall_tasks = [task for task in (self.archival_recall_task, self.conversation_recall_task) if task is not None]

        async def _build_preview_prompt_blocks() -> tuple[dict[str, str], list[PromptBlockDefinition]]:
            try:
                return await build_registered_prompt_blocks(
                    self.agent.name,
                    owner_agent_id=self.agent_db_id,
                    role=_role(self.agent),
                    registry=prompt_block_registry,
                    prompt_config=self.prompt_config if isinstance(self.prompt_config, dict) else None,
                    db_prompt_blocks=self.draft_db_prompt_blocks,
                    exclude_names=_RESOURCE_CATALOG_BLOCK_NAMES if self.prospective_context_blocks is not None else (),
                    user_timezone=self.user_timezone,
                )
            except ValueError as exc:
                if not self.is_saved_prompt_config:
                    raise
                logger.warning(
                    "Prompt preview rejected an invalid saved prompt composition",
                    event="prompt_preview.composition.invalid",
                    data={"agent_id": self.id, **exception_log_data(exc)},
                )
                raise _saved_prompt_configuration_invalid(exc) from exc

        preview_tasks = [file_contents_task, context_refs_task, kb_results_task, user_profile_task, *recall_tasks]
        try:
            self.preview_results = await asyncio.gather(
                cast(Awaitable[Any], file_contents_task),
                cast(Awaitable[Any], context_refs_task),
                cast(Awaitable[Any], kb_results_task),
                cast(Awaitable[Any], _build_preview_prompt_blocks()),
                cast(Awaitable[Any], user_profile_task),
                *(cast(Awaitable[Any], task) for task in recall_tasks),
            )
        except BaseException:
            # A failed or cancelled render stops the reads it started instead of leaving them running.
            await cancel_and_drain(preview_tasks)
            raise

    async def _resolve_catalog(self) -> None:
        self.file_contents = cast(list[dict[str, Any]], self.preview_results[0])
        self.context_resolution = cast(ContextRefResolution, self.preview_results[1])
        self.all_entities = self.context_resolution.entities
        self.kb_search = cast(KnowledgeSearchOutcome, self.preview_results[2])
        self.kb_results = self.kb_search.results
        self.context_blocks_snapshot, self.db_prompt_blocks = cast(
            tuple[dict[str, str], list[PromptBlockDefinition]],
            self.preview_results[3],
        )
        if self.prospective_context_blocks is not None:
            for name in _RESOURCE_CATALOG_BLOCK_NAMES:
                self.context_blocks_snapshot.pop(name, None)
            self.context_blocks_snapshot.update(self.prospective_context_blocks)
        self.preview_catalog = await _prompt_catalog(
            self.agent.name,
            self.agent_db_id,
            role=_role(self.agent),
            rows=self.draft_db_prompt_blocks if self.draft_db_prompt_blocks is not None else self.db_prompt_blocks,
        )
        try:
            self.effective_block_ids = project_prompt_block_ids(
                self.preview_catalog,
                self.prompt_config.get("block_ids", []) if isinstance(self.prompt_config, dict) else [],
            )
        except ValueError as exc:
            if self.is_saved_prompt_config:
                logger.warning(
                    "Prompt preview rejected an invalid saved prompt composition",
                    event="prompt_preview.composition.invalid",
                    data={"agent_id": self.id, **exception_log_data(exc)},
                )
                raise _saved_prompt_configuration_invalid(exc) from exc
            raise _composition_invalid("Invalid prompt composition.", exc) from exc
        self.user_profile = cast(RequestUserProfile | None, self.preview_results[4])
        self.archival_recall = (
            cast(AutoRecallOutcome[MemoryRecallMatch], self.archival_recall_task.result())
            if self.archival_recall_task is not None
            else None
        )
        self.conversation_recall = (
            cast(AutoRecallOutcome[ConversationRecallMatch], self.conversation_recall_task.result())
            if self.conversation_recall_task is not None
            else None
        )
        self.archival_recall_matches = list(self.archival_recall.matches) if self.archival_recall is not None else None

    async def _build_user_message(self) -> None:
        if self.request.attachment_ids and not self.file_contents:
            raise _preview_invalid("No valid attachments found.")

        message_text = self.request.message or ""
        self.model = self.request.model if self.request.model is not None else self.agent.config.llm_config.get("model")

        if any(is_ready_vision_file(content) for content in self.file_contents):
            self.model = await resolve_vision_model(self.current_user.tenant_name, self.model)

        llm_input = message_text
        if self.kb_results or self.file_contents or self.all_entities or self.context_resolution.unavailable:
            packed = build_llm_input_with_context_tags(
                message=llm_input,
                model=self.model,
                kb_results=self.kb_results,
                max_kb_results_per_kb=self.retrieval_options.context_chunk_limit,
                attachments=[attached_document(content) for content in self.file_contents],
                entities=self.all_entities,
                unavailable=self.context_resolution.unavailable,
            )
            llm_input = packed.llm_input

        if self.conversation_recall is not None and self.conversation_recall.matches:
            conversation_recall_body = await format_conversation_recall_best_effort(
                list(self.conversation_recall.matches),
                max_total_chars=self.memory_policy.conversation_max_chars,
                max_matches=self.memory_policy.conversation_limit,
                timeout_sec=_PREVIEW_FORMAT_CONVERSATION_RECALL_TIMEOUT,
                label="prompt_preview format_conversation_recall",
            )
        else:
            conversation_recall_body = None

        self.memory_prompt_reminders: list[str] = []
        # Prompt previews render recall context but do not persist turn metadata.
        _add_memory_recall_to_turn(
            self.archival_recall_matches,
            conversation_recall_body,
            self.memory_prompt_reminders,
            None,
            recall_owner_user_id=self.current_user.user_id,
        )
        warning_block = context_loading_warning_block(
            [
                *self.kb_search.warnings,
                *auto_recall_warnings("Saved memories", self.archival_recall),
                *auto_recall_warnings("Past conversations", self.conversation_recall),
            ]
        )
        if warning_block is not None:
            self.memory_prompt_reminders.append(warning_block)

        self.user_message_content: Any | None = build_user_content(
            enriched_text=llm_input,
            file_contents=self.file_contents,
            image_detail=self.request.image_detail,
        )

    async def _apply_prompt_blocks(self) -> None:
        self.settings_service.capture_client_timezone(
            self.current_user.user_id,
            client_timezone=self.request.client_timezone,
            user_settings=self.user_settings,
        )
        self.request_context = build_request_context(
            current_user=self.current_user,
            user_settings=self.user_settings,
            user_timezone=self.user_timezone,
            user_profile=self.user_profile,
            prompt_configs=self.prompt_configs,
            session_context=self.request.session_context,
        )
        self.request_context.agent_invocation_mode = self.request.invocation_mode
        self.request_context.retrieval_mode = self.retrieval_mode
        self.request_context.set_memory_policy(self.memory_policy)
        self.prompt_block_overrides = render_prompt_block_templates(
            registered_prompt_block_overrides(self.db_prompt_blocks),
            agent_name=self.agent.name,
            request_context=self.request_context,
        )
        for block_name, override in self.prompt_block_overrides.items():
            if override.type == "dynamic" and override.body is not None:
                self.context_blocks_snapshot[block_name] = override.body
        self.rendered_content_by_id = dict(self.context_blocks_snapshot)
        if self.prompt_block_overrides:
            self.request_context.set_prompt_block_overrides(self.prompt_block_overrides)
        self.request_context.set_db_prompt_block_rows(self.db_prompt_blocks)
        rendered_runtime_blocks = render_runtime_prompt_block_bodies(
            runtime_db_prompt_blocks(
                self.db_prompt_blocks,
                prompt_config=self.prompt_config if isinstance(self.prompt_config, dict) else None,
            ),
            rendered_overrides=self.prompt_block_overrides,
            agent_name=self.agent.name,
            request_context=self.request_context,
        )
        for runtime_block in rendered_runtime_blocks:
            if runtime_block.body is not None:
                self.rendered_content_by_id[runtime_block.name] = runtime_block.body
        prompt_block_payloads: list[PromptBlockDefinition | InlinePromptBlock] = [
            *rendered_runtime_blocks,
            *await prompt_block_payloads_for_principal(self.request.prompt_blocks, current_principal=self.current_user),
        ]
        self.runtime_prompt_groups = route_prompt_blocks(
            prompt_block_payloads,
            ordered_block_ids=(self.prompt_config.get("block_ids") if isinstance(self.prompt_config, dict) else None),
        )
        self.registered_prompt_groups = route_configured_registered_prompt_blocks(
            self.context_blocks_snapshot,
            agent_name=self.agent.name,
            role=_role(self.agent),
            prompt_config=self.prompt_config if isinstance(self.prompt_config, dict) else None,
            prompt_block_overrides=self.prompt_block_overrides,
            db_prompt_blocks=self.db_prompt_blocks,
        )
        if self.memory_prompt_reminders:
            self.runtime_prompt_groups.add_reminders(self.memory_prompt_reminders, name_prefix="memory_reminder")
        add_prompt_block_groups_to_request_context(
            self.request_context, self.runtime_prompt_groups, self.registered_prompt_groups
        )
        self.request_context.set_context_snapshots(
            build_context_snapshot_map(self.agent, self.id, self.context_blocks_snapshot)
        )


async def _preview_response(
    request: SystemPromptPreviewRequest, rendered: RenderedAgentRequest, current_user: AuthenticatedPrincipal
) -> SystemPromptPreviewResponse:
    """The preview of ``rendered``, with its input tokens counted on the model the request would run on."""
    agent, messages, tools, file_contents = rendered.agent, rendered.messages, rendered.tools, rendered.file_contents
    system_prompt = "\n\n".join(
        message.get("content", "")
        for message in messages
        if isinstance(message, dict)
        and (message.get("role") == "system" or getattr(message.get("role"), "value", None) == "system")
    ).strip()
    try:
        resolved_model = await resolve_tenant_model(
            current_user.tenant_name,
            rendered.model,
            task=f"agent '{agent.name}' prompt preview",
            principal=current_user,
            allow_fallback=False,
            require_vision=any(is_ready_vision_file(content) for content in file_contents),
            require_tools=bool(tools),
        )
    except TenantModelPolicyError as exc:
        raise _preview_invalid("The selected preview model is unavailable. Choose an enabled model.") from exc
    count_model = resolved_model.model
    messages = await resolve_attachment_images(messages, model=count_model)
    provider_count_available = isinstance(chat_adapter_for_model(count_model), InputTokenCounter)
    if request.token_count_mode == "provider":
        if not provider_count_available:
            raise _preview_invalid("The selected preview model does not support provider token counting.")
        try:
            estimated_tokens = await get_llm_service().count_preview_input_tokens(
                model=count_model, messages=messages, tools=tools, tenant_id=current_user.tenant_name
            )
        except ProviderRequestNotSent as exc:
            raise _preview_invalid("The provider cannot count this preview with the current configuration.") from exc
        except LLMRateLimitExceeded as exc:
            raise ApiError(
                429,
                ErrorCode.PROVIDER_TOKEN_COUNT_RATE_LIMITED,
                "Token counting request limit reached. Try again later.",
                {"retry_after_seconds": exc.retry_after_seconds},
            ) from exc
        except (ProviderTransportError, TimeoutError) as exc:
            raise ApiError(
                503,
                ErrorCode.PROVIDER_TOKEN_COUNT_UNAVAILABLE,
                "Provider token counting is unavailable. Try again.",
            ) from exc
    else:
        estimated_tokens = await asyncio.to_thread(
            count_local_tokens, model=count_model, messages=messages, tools=tools, default_image_estimate=True
        )

    db_rows_by_name = {block.name: block for block in rendered.db_prompt_blocks}
    rendered_blocks: list[RenderedPromptBlock] = []
    for block_id in rendered.effective_block_ids:
        override = rendered.prompt_block_overrides.get(block_id)
        body: str | None = (
            override.body
            if override is not None and override.body is not None
            else rendered.rendered_content_by_id.get(block_id)
        )
        if body is None:
            row = db_rows_by_name.get(block_id)
            if row is not None:
                body = row.body
        if body is None:
            registration = prompt_block_registry.get_block(block_id)
            if registration is not None and isinstance(registration.content, str):
                body = registration.content
        if body is not None:
            rendered_blocks.append(RenderedPromptBlock(block_id=block_id, body=body))

    preview_catalog_by_id = {item.id: item for item in rendered.catalog}
    return SystemPromptPreviewResponse(
        system_prompt=system_prompt,
        messages=messages,
        tokens_estimated=estimated_tokens,
        token_count_method="provider_estimate" if request.token_count_mode == "provider" else "local_estimate",
        token_count_model=count_model,
        provider_token_count_available=provider_count_available,
        assigned_blocks=[
            AssignedPromptBlock(block_id=block_id, label=preview_catalog_by_id[block_id].label)
            for block_id in rendered.effective_block_ids
        ],
        rendered_blocks=rendered_blocks,
        invocation_mode=request.invocation_mode,
        unavailable_sections=[
            UnavailablePromptSection(section="knowledge_bases", reason=warning.message)
            for warning in rendered.kb_warnings
        ],
    )
