"""The agent collection (``API-STANDARD.md`` §4): every agent, root or sub-agent, lives at ``/agents``.

- ``GET /agents``, ``POST /agents``, ``GET/PATCH/DELETE /agents/{agent_id}``: the agent and its configuration.
- ``GET /agents/new-agent-template``: what ``POST /agents`` applies to each omitted per-type list.
- ``GET /agents/{agent_id}/sub-agents`` and ``PUT/DELETE /agents/{agent_id}/sub-agents/{sub_agent_id}``: sub-agent
  links, built by ``agent_assignment_router``.

Resource assignments other than sub-agents change through each type's ``/agents/{agent_id}/<type>`` routes.
Errors are ``ApiError`` bodies.

Any signed-in user creates agents and becomes their creator (``created_by_user_id``). An agent's creator and tenant
admins change it: its fields, its assignments and sub-agents, its prompt blocks, and its deletion. Nobody else does.
"""

from dataclasses import asdict, replace
from typing import Annotated, Any, Literal, Self, cast

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.agent_configuration_errors import (
    AgentConfigurationConflict,
    AgentConfigurationTargetMissing,
    AgentNotAssignableError,
)
from agentflow_core.agent_request_options import (
    AGENT_REQUEST_ARTIFACT_TYPES_MAX_ITEMS,
    AGENT_REQUEST_ID_LIST_MAX_ITEMS,
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    validate_exact_non_empty_string,
    validate_optional_id_list,
)
from agentflow_core.agent_tool_requirements import RequiredToolError
from agentflow_core.agents.assignment_approval import ApprovalWaiverDenied
from agentflow_core.agents.catalog import list_agent_catalog
from agentflow_core.agents.configuration_service import (
    AgentConfigurationService,
    InvalidPromptCompositionError,
    InvalidToolAssignmentsError,
)
from agentflow_core.agents.new_agent_template import NewAgentTemplate, build_new_agent_template
from agentflow_core.agents.resource_drafts import ResourceDraftCreation
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_AUTHOR, RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.agent_assignment_routes import (
    AgentAssignmentSpec,
    AgentId,
    AgentIdPath,
    agent_assignment_router,
    load_assignment_agent,
    load_configurable_agent_config,
    load_visible_agent_config,
    require_agent_configuration_access,
)
from agentflow_core.app.endpoints.catalog_scope import bind_catalog_scope
from agentflow_core.app.endpoints.knowledge_bases.authorization import knowledge_base_assignment_authorizer
from agentflow_core.app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    is_tenant_admin_principal,
    principal_has_scope,
)
from agentflow_core.app.endpoints.prompt_block_scope import prompt_block_scope_invalid, prompt_block_scope_unavailable
from agentflow_core.app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from agentflow_core.app.endpoints.shared import (
    PromptBlockCreateMutation,
    get_agent_registry,
    invalidate_runtime_caches_after_commit,
    validate_resource_uuid_ids,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog.agent_catalog_access import (
    AgentCatalogAccessDenied,
    AgentNotConfigurable,
    AgentResourceNotVisible,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.config.agent_execution import DEFAULT_MAX_TURNS
from agentflow_core.config.agent_identity import is_main_agent
from agentflow_core.database.agent_definition_history import AgentDefinitionRevisionConflict
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import AgentsNotFoundError
from agentflow_core.database.prompt_block_ownership import PromptBlockOwnershipError
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    executable_is_enabled_by_runtime_decisions,
    merge_runtime_effective_model_policy,
    runtime_resource_decisions,
)
from agentflow_core.icons.contracts import IconSelection
from agentflow_core.identity.authorization import (
    principal_can_administer_agent_resources,
    principal_can_change_owned_resource,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.kb_retrieval_options import KBRetrievalOptions
from agentflow_core.llm.llm_config import (
    build_llm_config,
    validate_llm_config_update,
)
from agentflow_core.llm.reasoning import (
    ReasoningNotSupportedError,
)
from agentflow_core.llm.tenant_llm_types import ResolvedAgentLlmConfig
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.mentions.catalog import list_mention_types
from agentflow_core.models.agent_models import DEFAULT_KEEP_MESSAGES
from agentflow_core.models.prompt_chips import PROMPT_CHIP_MAX_ITEMS, PromptChip, PromptChipSource
from agentflow_core.models.response_policy import ReplyMode, reply_mode
from agentflow_core.personalization import (
    DEFAULT_SUB_AGENT_VERBOSITY,
    ResponseStyle,
    ResponseVerbosity,
    ResponseVoice,
    validate_style,
    validate_verbosity,
    validate_voice,
)
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service, resolved_agent_llm_config
from agentflow_core.tools.assignment import ToolAssignmentConfig, ToolAssignmentOverrides, assignment_overrides
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.prompt_validation import validate_prompt_block_ids

router = APIRouter(tags=["agents"])

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
_ADMIN_MESSAGE = "Tenant admin permission required for agent changes."
_AUTHOR_MESSAGE = "A signed-in user is required to create or change agents."


# =============================================================================
# MODELS
# =============================================================================


class AgentPerformanceStats(BaseModel):
    name: str
    total_requests: int
    success_count: int
    error_count: int
    success_rate: float
    total_duration: float
    avg_duration: float


class ResolvedLLMConfig(BaseModel):
    """The model and generation values the agent's turns run with, from the runtime's model waterfall."""

    model: str | None = Field(description="The model turns run on; null only when no tenant model can run the agent.")
    temperature: float | None = Field(description="Stored value fitted to the model, else the model's default.")
    top_p: float | None = Field(description="Stored value, else the provider default; null when the model rejects it.")
    frequency_penalty: float | None = Field(
        description="Stored value, else the provider default; null when the model rejects it."
    )
    presence_penalty: float | None = Field(
        description="Stored value, else the provider default; null when the model rejects it."
    )
    max_tokens: int | None = Field(
        description="The output limit sent, fitted to the model and context; null when no model can run the agent."
    )
    reasoning: dict[str, Any] | None = Field(description="The reasoning intent turns send; null when model is null.")


class AgentSummary(CatalogResourceBase):
    """An agent in ``GET /agents`` and ``GET /agents/{agent_id}/sub-agents``.

    ``agents`` lists the parents the agent is assigned to as a sub-agent. ``default_for_new_agent`` is always false:
    the new-agent template assigns no sub-agents.
    """

    label: str | None
    display_name: str = Field(description="Server-resolved name: tenant override, then label, then the agent name.")
    default_display_name: str = Field(description="The name shown when the agent has no tenant override.")
    display_name_override: str | None = Field(description="The tenant's display name for this agent.")
    created_by_user_id: str | None
    icon: str | None
    icon_url: str | None
    icon_display: str | None
    icon_color: str | None
    role: Literal["agent", "sub_agent"]
    can_be_chat_root: bool = Field(
        description="False when the agent carries no tools of its own and runs only with a parent's tool scope."
    )
    performance_stats: AgentPerformanceStats
    tool_count: int
    sub_agent_count: int
    knowledge_base_count: int
    skill_count: int
    llm_config: dict[str, Any] = Field(description="The stored settings; an absent key is resolved per run.")
    resolved_llm_config: ResolvedLLMConfig
    memory_policy: MemoryPolicy
    kb_retrieval_options: KBRetrievalOptions
    prompt_chips: list[PromptChip]
    prompt_chips_source: PromptChipSource
    default_prompt_chips: list[PromptChip]
    tool_definition: dict[str, Any] | None = Field(description="The delegation tool schema for sub-agents.")


class AgentDetail(AgentSummary):
    """One agent with its complete configuration."""

    revision: int

    tenant_configurable_llm: bool
    additional_context: dict[str, Any] | None
    max_turns: int
    keep_messages: int
    voice: ResponseVoice
    style: ResponseStyle
    verbosity: ResponseVerbosity
    reply_mode: ReplyMode
    animation_type: str | None


class NewAgentTemplateResponse(BaseModel):
    """The resource ids a new agent receives for each list ``POST /agents`` omits."""

    tool_ids: list[str]
    skill_ids: list[str]
    artifact_type_ids: list[str]
    knowledge_base_ids: list[str]
    prompt_block_ids: list[str]
    mention_type_ids: list[str]
    parent_ids: list[str]
    resolved_llm_config: ResolvedLLMConfig = Field(
        description="What a new agent created with no llm_config runs with in this tenant."
    )


def _validate_unique_ids(value: list[str], field_name: str, *, max_items: int = AGENT_REQUEST_ID_LIST_MAX_ITEMS):
    validated = cast(list[str], validate_optional_id_list(value, field_name, max_items=max_items))
    if len(validated) != len(set(validated)):
        raise ValueError(f"'{field_name}' cannot contain duplicate values")
    return validated


class _AgentSettings(BaseModel):
    """Validators shared by create and update."""

    model_config = ConfigDict(extra="forbid")

    @field_validator("voice", check_fields=False)
    @classmethod
    def validate_voice_setting(cls, value: str | None) -> str | None:
        return validate_voice(value) if value is not None else None

    @field_validator("style", check_fields=False)
    @classmethod
    def validate_style_setting(cls, value: str | None) -> str | None:
        return validate_style(value) if value is not None else None

    @field_validator("verbosity", check_fields=False)
    @classmethod
    def validate_verbosity_setting(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None


class AgentCreateRequest(_AgentSettings):
    """``POST /agents``.

    An omitted per-type id list gets the new-agent template; an explicit list, ``[]`` too, is used exactly.
    """

    name: str = Field(..., min_length=1, max_length=255)
    label: str | None = Field(default=None, max_length=255)
    description: str = Field(..., min_length=1)
    llm_config: dict[str, Any] | None = None
    memory_policy: MemoryPolicy = Field(default_factory=MemoryPolicy)
    icon: IconSelection = "group"
    icon_type: str | None = Field(default=None, description="Accepted and ignored; it has no effect.")
    icon_color: str | None = None
    animation_type: str | None = None
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    reply_mode: ReplyMode = "when_relevant"
    available: StrictBool = True
    max_turns: int = Field(default=DEFAULT_MAX_TURNS, strict=True, ge=0, le=2_147_483_647)
    keep_messages: int = Field(
        default=DEFAULT_KEEP_MESSAGES,
        strict=True,
        ge=0,
        le=2_147_483_647,
        description="Recent user messages retained verbatim at compaction; 0 retains none.",
    )
    additional_context: dict[str, Any] | None = None
    sub_agent_ids: list[str] = Field(default_factory=list)
    sub_agent_assignment_overrides: dict[str, ToolAssignmentOverrides] = Field(default_factory=dict)
    tool_assignment_overrides: dict[str, ToolAssignmentOverrides] = Field(default_factory=dict)
    voice: ResponseVoice = "default"
    style: ResponseStyle = "default"
    verbosity: ResponseVerbosity = DEFAULT_SUB_AGENT_VERBOSITY
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)
    tool_ids: list[str] | SkipJsonSchema[None] = None
    skill_ids: list[str] | SkipJsonSchema[None] = None
    artifact_type_ids: list[str] | SkipJsonSchema[None] = None
    knowledge_base_ids: list[str] | SkipJsonSchema[None] = None
    guardrail_ids: list[str] = Field(
        default_factory=list, description="Guardrails the new agent holds; a new agent holds none unless listed."
    )
    prompt_block_ids: list[str] | SkipJsonSchema[None] = None
    mention_type_ids: list[str] | SkipJsonSchema[None] = None
    parent_ids: list[str] | SkipJsonSchema[None] = None
    tool_approval_overrides: dict[str, StrictBool] | SkipJsonSchema[None] = Field(
        default=None, description="Approval setting per assigned tool id."
    )
    block_mutations: list[PromptBlockCreateMutation] | SkipJsonSchema[None] = Field(
        default=None,
        description="Agent-owned prompt blocks created with the agent; each must be selected in prompt_block_ids.",
    )

    @model_validator(mode="after")
    def validate_create(self) -> Self:
        nulls = sorted(name for name in self.model_fields_set if getattr(self, name) is None and name in _NULL_REJECTED)
        if nulls:
            raise ValueError(f"Fields cannot be null; omit them for the template: {', '.join(nulls)}")
        if set(self.sub_agent_assignment_overrides) - set(self.sub_agent_ids):
            raise ValueError("Overrides require an assigned sub-agent")
        if self.block_mutations is not None:
            if self.prompt_block_ids is None:
                raise ValueError("block_mutations require prompt_block_ids to select the created blocks")
            created_ids = [mutation.block_id for mutation in self.block_mutations]
            if len(created_ids) != len(set(created_ids)):
                raise ValueError("block_mutations contains duplicate block ids")
            unselected = set(created_ids) - set(self.prompt_block_ids)
            if unselected:
                raise ValueError(f"Created prompt blocks must be selected in prompt_block_ids: {sorted(unselected)}")
        return self

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return cast(str, validate_exact_non_empty_string(value, "name", required=True))

    @field_validator("tool_ids")
    @classmethod
    def validate_tool_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        if value is None:
            return None
        field_name = cast(str, info.field_name)
        return validate_resource_uuid_ids(value, field_name, max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS)

    @field_validator("skill_ids", "artifact_type_ids", "knowledge_base_ids")
    @classmethod
    def validate_uuid_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        maximum = (
            AGENT_REQUEST_ARTIFACT_TYPES_MAX_ITEMS
            if info.field_name == "artifact_type_ids"
            else AGENT_REQUEST_ID_LIST_MAX_ITEMS
        )
        field_name = cast(str, info.field_name)
        return validate_resource_uuid_ids(value, field_name, max_items=maximum) if value is not None else None

    @field_validator("guardrail_ids", "mention_type_ids", "parent_ids", "sub_agent_ids")
    @classmethod
    def validate_exact_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        return _validate_unique_ids(value, cast(str, info.field_name)) if value is not None else None

    @field_validator("prompt_block_ids")
    @classmethod
    def validate_prompt_block_id_list(cls, value: list[str] | None) -> list[str] | None:
        return validate_prompt_block_ids(value, field_name="prompt_block_ids") if value is not None else None

    @field_validator("llm_config")
    @classmethod
    def build_llm_config_setting(cls, value: JsonObject | None) -> JsonObject | None:
        return build_llm_config(value) if value is not None else None


_NULL_REJECTED = frozenset(
    {
        "tool_ids",
        "skill_ids",
        "artifact_type_ids",
        "knowledge_base_ids",
        "prompt_block_ids",
        "mention_type_ids",
        "parent_ids",
        "tool_approval_overrides",
        "block_mutations",
    }
)


class AgentUpdateRequest(_AgentSettings):
    """``PATCH /agents/{agent_id}``: omitted fields keep their value.

    Bundled agents keep their registration name; use the display-name override to rename one.
    ``prompt_chips: null`` restores the defaults.
    """

    expected_revision: int | None = Field(default=None, strict=True, ge=1, le=2_147_483_647)
    available: StrictBool | SkipJsonSchema[None] = None
    name: str | SkipJsonSchema[None] = None
    label: Annotated[str, Field(max_length=255)] | SkipJsonSchema[None] = None
    description: str | SkipJsonSchema[None] = None
    llm_config: dict[str, Any] | SkipJsonSchema[None] = None
    memory_policy: MemoryPolicy | SkipJsonSchema[None] = None
    icon: IconSelection | SkipJsonSchema[None] = None
    icon_type: str | SkipJsonSchema[None] = Field(default=None, description="Accepted and ignored; it has no effect.")
    icon_color: str | SkipJsonSchema[None] = None
    animation_type: str | SkipJsonSchema[None] = None
    kb_retrieval_options: KBRetrievalOptions | SkipJsonSchema[None] = None
    additional_context: dict[str, Any] | SkipJsonSchema[None] = None
    max_turns: int | SkipJsonSchema[None] = None
    reply_mode: ReplyMode | SkipJsonSchema[None] = None
    voice: ResponseVoice | SkipJsonSchema[None] = None
    style: ResponseStyle | SkipJsonSchema[None] = None
    verbosity: ResponseVerbosity | SkipJsonSchema[None] = None
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)
    display_name_override: Annotated[str, Field(max_length=255)] | None = Field(
        default=None,
        description=(
            f"The tenant's display name for this agent; null clears it. Requires `{AGENT_IDENTITY_WRITE_SCOPE}` or "
            "tenant-admin authority when it is the only field."
        ),
    )

    @model_validator(mode="after")
    def reject_ambiguous_nulls(self) -> Self:
        nullable = {"prompt_chips", "display_name_override"}
        nulls = sorted(name for name in self.model_fields_set - nullable if getattr(self, name) is None)
        if nulls:
            raise ValueError(f"Fields cannot be null; omit them to keep their values: {', '.join(nulls)}")
        return self

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return cast(str | None, validate_exact_non_empty_string(value, "name", required=False))

    @field_validator("llm_config")
    @classmethod
    def validate_llm_config_setting(cls, value: JsonObject | None) -> JsonObject | None:
        return validate_llm_config_update(value) if value is not None else None

    @field_validator("display_name_override")
    @classmethod
    def validate_display_name_override(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("display_name_override cannot be blank; send null to clear it")
        return stripped

    def updates(self) -> dict[str, object]:
        """The agent fields to write, keyed by column; values are this request's validated fields."""
        return self.model_dump(
            include=self.model_fields_set - {"display_name_override", "icon_type", "expected_revision"}
        )


# =============================================================================
# AUTHORIZATION AND LOADING
# =============================================================================


async def _is_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_ADMIN_MESSAGE)


async def _require_admin(current_user: AuthenticatedPrincipal) -> None:
    if not await _is_admin(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_ADMIN_REQUIRED, _ADMIN_MESSAGE)


def _is_identity_update(current_user: AuthenticatedPrincipal, request: AgentUpdateRequest) -> bool:
    """A user or machine principal with the agent-identity scope alone updates ``display_name_override`` of any
    agent."""
    return (
        request.model_fields_set - {"expected_revision"} == {"display_name_override"}
        and current_user.principal_kind in {"human", "service"}
        and principal_has_scope(current_user, AGENT_IDENTITY_WRITE_SCOPE)
    )


async def _require_reader(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    """Every principal reads the agents offered to it; unavailable agents need tenant admin."""
    if include_unavailable:
        await _require_admin(current_user)


def _not_found(agent_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND, ErrorCode.AGENT_NOT_FOUND, f"Agent '{agent_id}' not found.", {"agent_id": agent_id}
    )


def _unavailable(agent_id: str, name: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.AGENT_UNAVAILABLE,
        f"Agent '{name}' is not available in this workspace.",
        {"agent_id": agent_id},
    )


async def _invalidate_runtime_caches(*agent_ids: str) -> None:
    await invalidate_runtime_caches_after_commit(
        *agent_ids,
        tools=True,
        operation="agent mutation",
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


# =============================================================================
# RESPONSES
# =============================================================================


async def _catalog(
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool,
    detail_agent_id: str | None = None,
    session: DbSession | None = None,
) -> tuple[dict[str, tuple[Any, dict[str, Any]]], dict[str, list[str]]]:
    """Every agent the caller may see, by id, plus the active parent ids of each agent.

    Without ``include_unavailable`` the catalog leaves out unavailable agents and agents the caller's runtime scope
    disables.
    """
    registry = get_agent_registry()
    entries = await list_agent_catalog(registry, detail_agent_id=detail_agent_id, session=session)
    decisions = runtime_resource_decisions(current_user)
    catalog: dict[str, tuple[Any, dict[str, Any]]] = {}
    parents: dict[str, list[str]] = {}
    for entry, listed in entries:
        payload = {key: value for key, value in listed.items() if key != "parent_ids"}
        if not agent_is_accessible(entry.name, current_user):
            continue
        if not include_unavailable and not executable_is_enabled_by_runtime_decisions(
            decisions, executable=entry, resource_name=entry.name
        ):
            continue
        catalog[listed["id"]] = (entry, payload)
        parents[listed["id"]] = listed["parent_ids"]
    return catalog, parents


def _resolved_llm_config(model_policy: TenantModelPolicy, llm_config: dict[str, Any]) -> ResolvedAgentLlmConfig:
    """What an agent's turns run with, from the runtime resolvers."""
    return resolved_agent_llm_config(model_policy, llm_config)


async def tenant_model_policy(
    current_user: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> TenantModelPolicy:
    """The caller's effective model policy: the tenant's, narrowed by the caller's runtime scope."""
    policy = await get_tenant_llm_service().get_model_policy(current_user.tenant_name, session=session)
    return merge_runtime_effective_model_policy(policy, current_user)


def _summary_values(
    payload: dict[str, Any],
    *,
    parent_ids: list[str],
    names: dict[str, str],
    current_user: AuthenticatedPrincipal,
    model_policy: TenantModelPolicy,
) -> dict[str, Any]:
    return {
        **payload,
        "resolved_llm_config": _resolved_llm_config(model_policy, payload["llm_config"]),
        "editable": principal_can_change_owned_resource(current_user, payload["created_by_user_id"]),
        "default_for_new_agent": False,
        "agents": [
            ResourceAgentRef(id=parent_id, name=names[parent_id]) for parent_id in parent_ids if parent_id in names
        ],
    }


def _summaries(
    catalog: dict[str, tuple[Any, dict[str, Any]]],
    parents: dict[str, list[str]],
    agent_ids: list[str],
    *,
    current_user: AuthenticatedPrincipal,
    model_policy: TenantModelPolicy,
) -> list[AgentSummary]:
    names = {agent_id: payload["name"] for agent_id, (_entry, payload) in catalog.items()}
    return [
        AgentSummary(
            **_summary_values(
                catalog[agent_id][1],
                parent_ids=parents.get(agent_id, []),
                names=names,
                current_user=current_user,
                model_policy=model_policy,
            )
        )
        for agent_id in agent_ids
        if agent_id in catalog
    ]


async def _detail(agent_id: str, current_user: AuthenticatedPrincipal) -> AgentDetail:
    catalog, parents = await _catalog(current_user, include_unavailable=True, detail_agent_id=agent_id)
    if agent_id not in catalog:
        raise _not_found(agent_id)
    entry, payload = catalog[agent_id]
    config = entry.config
    names = {other_id: other_payload["name"] for other_id, (_entry, other_payload) in catalog.items()}
    return AgentDetail(
        **_summary_values(
            payload,
            parent_ids=parents.get(agent_id, []),
            names=names,
            current_user=current_user,
            model_policy=await tenant_model_policy(current_user),
        ),
        revision=config.revision,
        tenant_configurable_llm=config.is_system_agent,
        additional_context=config.additional_context,
        max_turns=config.max_turns,
        keep_messages=config.keep_messages,
        voice=config.voice,
        style=config.style,
        verbosity=config.verbosity,
        reply_mode=reply_mode(config.metadata),
        animation_type=(config.metadata or {}).get("animation_type"),
    )


# =============================================================================
# ROUTES
# =============================================================================

# Agents are a tenant configuration catalog; the cap bounds the response, not today's catalogs.
AGENT_LIST_LIMIT = 200


@router.get(
    "/agents",
    summary="List agents",
    response_model=list[AgentSummary],
    responses=api_error_responses(403),
)
async def list_agents(
    current_user: CurrentUser,
    include_unavailable: Annotated[
        bool, Query(description="Include unavailable agents and agents the caller's runtime scope disables")
    ] = False,
    name: Annotated[str | None, Query(description="Only the agent with this exact name")] = None,
    limit: Annotated[
        int, Query(ge=1, le=AGENT_LIST_LIMIT, description="Most agents to return, most recently updated first")
    ] = AGENT_LIST_LIMIT,
) -> list[AgentSummary]:
    await _require_reader(current_user, include_unavailable)
    catalog, parents = await _catalog(current_user, include_unavailable=include_unavailable)
    # The cap applies after the per-caller access filter (a SQL LIMIT would return fewer visible agents), and the
    # full catalog still resolves every listed agent's parent names.
    agent_ids = [agent_id for agent_id, (entry, _payload) in catalog.items() if name is None or entry.name == name][
        :limit
    ]
    return _summaries(
        catalog,
        parents,
        agent_ids,
        current_user=current_user,
        model_policy=await tenant_model_policy(current_user),
    )


@router.get(
    "/agents/new-agent-template",
    summary="Get the new-agent template",
    response_model=NewAgentTemplateResponse,
    responses=api_error_responses(403),
    dependencies=[authorize(AGENT_AUTHOR, detail=_AUTHOR_MESSAGE)],
)
async def get_new_agent_template(current_user: CurrentUser) -> NewAgentTemplateResponse:
    template = await _new_agent_template(current_user)
    return NewAgentTemplateResponse(
        **asdict(template),
        resolved_llm_config=ResolvedLLMConfig.model_validate(
            _resolved_llm_config(await tenant_model_policy(current_user), {})
        ),
    )


async def _new_agent_template(current_user: AuthenticatedPrincipal) -> NewAgentTemplate:
    """The caller's template. A non-admin's new agent has no parents: assigning a sub-agent changes the parent, and the
    template parents are agents only an admin may change."""
    template = await build_new_agent_template(await get_database())
    if principal_can_administer_agent_resources(current_user):
        return template
    return replace(template, parent_ids=[])


def _template(template: NewAgentTemplate | None) -> NewAgentTemplate:
    assert template is not None, "the template is built whenever a templated list is omitted"
    return template


async def _mention_type_keys(mention_type_ids: list[str]) -> list[str]:
    """The keys of the requested available mention types, in request order."""
    by_id = {
        definition.id: definition
        for definition in await list_mention_types(await get_database(), include_unavailable=False)
    }
    unknown = [mention_type_id for mention_type_id in mention_type_ids if mention_type_id not in by_id]
    if unknown:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.AGENT_INVALID,
            f"Mention types not found or unavailable: {', '.join(unknown)}.",
            {"mention_type_ids": cast(Any, unknown)},
        )
    return [by_id[mention_type_id].key for mention_type_id in mention_type_ids]


@router.post(
    "/agents",
    summary="Create an agent",
    status_code=status.HTTP_201_CREATED,
    response_model=AgentDetail,
    responses=api_error_responses(403, 409, 422, 503),
    dependencies=[authorize(AGENT_AUTHOR, detail=_AUTHOR_MESSAGE)],
)
async def create_agent(request: AgentCreateRequest, http_request: Request, current_user: CurrentUser) -> AgentDetail:
    return await _create_agent(request, http_request, current_user)


async def _create_agent(
    request: AgentCreateRequest,
    http_request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    expected_tool_ids: list[str] | None = None,
    prior_disabled_tool_ids: list[str] | None = None,
    draft_creation: ResourceDraftCreation | None = None,
) -> AgentDetail:
    """Create an agent the caller owns. A non-admin's parents must be agents they may change, and its tools and
    knowledge bases ones they can see."""
    current_user = await bind_catalog_scope(http_request, current_user)
    template = (
        await _new_agent_template(current_user)
        if None
        in (
            request.tool_ids,
            request.skill_ids,
            request.artifact_type_ids,
            request.knowledge_base_ids,
            request.prompt_block_ids,
            request.parent_ids,
        )
        else None
    )
    parent_ids = request.parent_ids if request.parent_ids is not None else _template(template).parent_ids
    try:
        created = await AgentConfigurationService.create_agent(
            user_id=current_user.user_id,
            audit_principal=current_user,
            draft_creation=draft_creation,
            name=request.name,
            description=request.description,
            parent_ids=parent_ids,
            tool_ids=request.tool_ids if request.tool_ids is not None else _template(template).tool_ids,
            kb_ids=request.knowledge_base_ids
            if request.knowledge_base_ids is not None
            else _template(template).knowledge_base_ids,
            skill_ids=request.skill_ids if request.skill_ids is not None else _template(template).skill_ids,
            artifact_ids=request.artifact_type_ids
            if request.artifact_type_ids is not None
            else _template(template).artifact_type_ids,
            guardrail_ids=request.guardrail_ids,
            mention_type_keys=await _mention_type_keys(request.mention_type_ids)
            if request.mention_type_ids is not None
            else None,
            label=request.label,
            llm_config=request.llm_config,
            memory_policy=request.memory_policy,
            icon=request.icon,
            icon_color=request.icon_color,
            animation_type=request.animation_type,
            kb_retrieval_options=request.kb_retrieval_options,
            creation_metadata={"reply_mode": request.reply_mode} if "reply_mode" in request.model_fields_set else None,
            available=request.available,
            max_turns=request.max_turns,
            keep_messages=request.keep_messages,
            additional_context=request.additional_context,
            sub_agent_ids=request.sub_agent_ids,
            sub_agent_assignment_overrides=request.sub_agent_assignment_overrides,
            tool_assignment_overrides=request.tool_assignment_overrides,
            expected_tool_ids=expected_tool_ids,
            prior_disabled_tool_ids=prior_disabled_tool_ids,
            voice=request.voice,
            style=request.style,
            verbosity=request.verbosity,
            prompt_chips=request.prompt_chips,
            tool_approval_overrides=request.tool_approval_overrides,
            block_ids=request.prompt_block_ids
            if request.prompt_block_ids is not None
            else _template(template).prompt_block_ids,
            block_mutations=[mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations]
            if request.block_mutations is not None
            else None,
            authorize_kb_assignment=await knowledge_base_assignment_authorizer(http_request, current_user),
        )
    except (AgentConfigurationTargetMissing, AgentsNotFoundError) as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.AGENT_INVALID, str(exc)) from exc
    except AgentCatalogAccessDenied as exc:
        raise ApiError(403, ErrorCode.AGENT_CATALOG_DENIED, str(exc)) from exc
    except AgentNotConfigurable as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_CONFIGURATION_FORBIDDEN, str(exc)) from exc
    except AgentResourceNotVisible as exc:
        # A resource the caller cannot see is not found, as on the assignment routes.
        if exc.tool_ids:
            raise ApiError(
                status.HTTP_404_NOT_FOUND,
                ErrorCode.TOOL_NOT_FOUND,
                str(exc),
                {"tool_ids": list[JsonValue](exc.tool_ids)},
            ) from exc
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
            str(exc),
            {"knowledge_base_ids": list[JsonValue](exc.knowledge_base_ids)},
        ) from exc
    except ApprovalWaiverDenied as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_APPROVAL_WAIVER_FORBIDDEN, str(exc)) from exc
    except PromptBlockOwnershipError:
        raise prompt_block_scope_invalid() from None
    except (InvalidToolAssignmentsError, InvalidPromptCompositionError) as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.AGENT_INVALID, str(exc)) from exc
    except PluginProviderUnavailableError:
        raise prompt_block_scope_unavailable() from None
    except (AgentConfigurationConflict, RequiredToolError) as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.AGENT_CONFLICT, str(exc)) from exc
    assert created.id is not None
    await _invalidate_runtime_caches(created.id, *parent_ids, *request.sub_agent_ids)
    return await _detail(created.id, current_user)


@router.get(
    "/agents/{agent_id}",
    summary="Get an agent",
    response_model=AgentDetail,
    responses=api_error_responses(403, 404),
)
async def get_agent(agent_id: AgentIdPath, current_user: CurrentUser) -> AgentDetail:
    await load_assignment_agent(agent_id, current_user)
    return await _detail(agent_id, current_user)


@router.patch(
    "/agents/{agent_id}",
    summary="Update an agent",
    response_model=AgentDetail,
    responses=api_error_responses(403, 404, 409, 422),
    # The agent's creator or a tenant admin; the agent-identity scope alone sets display_name_override.
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def update_agent(agent_id: AgentIdPath, request: AgentUpdateRequest, current_user: CurrentUser) -> AgentDetail:
    return await _update_agent(agent_id, request, current_user)


async def _update_agent(
    agent_id: str,
    request: AgentUpdateRequest,
    current_user: AuthenticatedPrincipal,
    *,
    restored_from_revision: int | None = None,
    clear_definition_fields: frozenset[str] = frozenset(),
) -> AgentDetail:
    agent = await load_visible_agent_config(agent_id, current_user)
    if not _is_identity_update(current_user, request):
        require_agent_configuration_access(current_user, agent)
    if request.available is False and is_main_agent(agent):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.AGENT_ALWAYS_AVAILABLE,
            f"{agent.name} is always available.",
            {"agent_id": agent_id},
        )
    updates = request.updates()
    if "display_name_override" in request.model_fields_set:
        updates["display_name_override"] = request.display_name_override
    if updates:
        try:
            updated = await AgentConfigurationService.update_agent(
                agent_id,
                updates,
                expected_revision=request.expected_revision,
                audit_principal=current_user,
                restored_from_revision=restored_from_revision,
                clear_definition_fields=clear_definition_fields,
            )
        except AgentDefinitionRevisionConflict as exc:
            raise ApiError(
                409,
                ErrorCode.AGENT_REVISION_CONFLICT,
                "The agent changed. Reload before saving.",
                {"current_revision": exc.current_revision},
            ) from exc
        except PermissionError as exc:
            raise ApiError(
                status.HTTP_409_CONFLICT, ErrorCode.AGENT_SYSTEM_READONLY, str(exc), {"agent_id": agent_id}
            ) from exc
        except ReasoningNotSupportedError:
            raise
        except RequiredToolError as exc:
            raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.AGENT_CONFLICT, str(exc)) from exc
        except LookupError as exc:
            raise _not_found(agent_id) from exc
        except ValueError as exc:
            raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.AGENT_INVALID, str(exc)) from exc
        if updated is None:
            raise _not_found(agent_id)
    parents = (await AgentConfigurationService.list_active_parent_ids_by_child([agent_id])).get(agent_id, [])
    await _invalidate_runtime_caches(agent_id, *parents)
    return await _detail(agent_id, current_user)


@router.delete(
    "/agents/{agent_id}",
    summary="Delete an agent",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
    dependencies=[authorize(AGENT_AUTHOR, detail=_AUTHOR_MESSAGE)],
)
async def delete_agent(agent_id: AgentIdPath, current_user: CurrentUser) -> Response:
    """An agent's creator or a tenant admin deletes an active, workspace-created agent."""
    config = await load_configurable_agent_config(agent_id, current_user)
    if config.is_system_agent:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.AGENT_SYSTEM_READONLY,
            f"Code-defined agent '{config.name}' cannot be deleted.",
            {"agent_id": agent_id},
        )
    parents = (await AgentConfigurationService.list_active_parent_ids_by_child([agent_id])).get(agent_id, [])
    try:
        deleted = await AgentConfigurationService.delete_agent(agent_id, audit_principal=current_user)
    except PermissionError as exc:
        raise ApiError(409, ErrorCode.AGENT_SYSTEM_READONLY, "Code-defined agents cannot be deleted.") from exc
    if not deleted:
        raise _not_found(agent_id)
    await _invalidate_runtime_caches(agent_id, *parents)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# =============================================================================
# SUB-AGENT LINKS
# =============================================================================


async def _list_sub_agents(
    agent: Any, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
) -> list[AgentSummary]:
    catalog, parents = await _catalog(current_user, include_unavailable=include_unavailable, session=session)
    child_ids = sorted(child_id for child_id, parent_ids in parents.items() if agent.id in parent_ids)
    return _summaries(
        catalog,
        parents,
        child_ids,
        current_user=current_user,
        model_policy=await tenant_model_policy(current_user, session=session),
    )


async def _sub_agent_summary(child_id: str, current_user: AuthenticatedPrincipal) -> AgentSummary:
    catalog, parents = await _catalog(current_user, include_unavailable=True)
    summaries = _summaries(
        catalog,
        parents,
        [child_id],
        current_user=current_user,
        model_policy=await tenant_model_policy(current_user),
    )
    if not summaries:
        raise _not_found(child_id)
    return summaries[0]


async def _assign_sub_agent(
    agent: Any, sub_agent_id: str, current_user: AuthenticatedPrincipal, body: ToolAssignmentConfig | None = None
) -> AgentSummary:
    child = await load_assignment_agent(sub_agent_id, current_user)
    db = await get_database()
    child_config = await AgentDefinitionStore(db).get_agent(sub_agent_id)
    if child_config is None or not child_config.is_active:
        raise _not_found(sub_agent_id)
    if not child_config.available:
        raise _unavailable(sub_agent_id, child.name)
    try:
        if body is None:
            await AgentConfigurationService.assign_sub_agent(agent.id, sub_agent_id)
        else:
            await AgentConfigurationService.assign_sub_agent(
                agent.id,
                sub_agent_id,
                overrides=ToolAssignmentOverrides.model_validate(assignment_overrides(body)),
                principal=current_user,
            )
    except ApprovalWaiverDenied as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_APPROVAL_WAIVER_FORBIDDEN, str(exc)) from exc
    except AgentNotAssignableError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT, ErrorCode.AGENT_NOT_ASSIGNABLE, str(exc), {"sub_agent_id": sub_agent_id}
        ) from exc
    except AgentConfigurationTargetMissing as exc:
        raise _not_found(sub_agent_id) from exc
    except RequiredToolError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.AGENT_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.AGENT_CYCLE,
            str(exc),
            {"agent_id": agent.id, "sub_agent_id": sub_agent_id},
        ) from exc
    await _invalidate_runtime_caches(agent.id, sub_agent_id)
    return await _sub_agent_summary(sub_agent_id, current_user)


async def _unassign_sub_agent(agent: Any, sub_agent_id: str, current_user: AuthenticatedPrincipal) -> None:
    await load_assignment_agent(sub_agent_id, current_user)
    await AgentConfigurationService.unassign_sub_agent(agent.id, sub_agent_id)
    await _invalidate_runtime_caches(agent.id, sub_agent_id)


async def _require_assignment_reader(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    await _require_reader(current_user, include_unavailable)


SUB_AGENT_ASSIGNMENTS = AgentAssignmentSpec(
    segment="sub-agents",
    id_param="sub_agent_id",
    id_type=AgentId,
    response_model=AgentSummary,
    authorize_read=_require_assignment_reader,
    write_policy=authorize(AGENT_AUTHOR, detail=_AUTHOR_MESSAGE),
    list_assigned=_list_sub_agents,
    assign=_assign_sub_agent,
    assign_body=ToolAssignmentConfig,
    unassign=_unassign_sub_agent,
)
router.include_router(agent_assignment_router(SUB_AGENT_ASSIGNMENTS))
