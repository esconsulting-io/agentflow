"""
Tools API Endpoints.

Exposes the tool catalog (``tools`` table): list, detail, custom-tool create, partial update (workspace
availability and sharing, the approval default, argument locks, and a custom tool's definition), custom-tool delete,
and approval statistics.

Any signed-in user creates custom tools. A tool a regular user creates is private (``is_public`` false): only its
creator sees and assigns it, until a tenant admin shares it with the workspace. Its creator or a tenant admin edits and
deletes it; workspace availability, sharing, approval defaults and argument locks stay with tenant admins.
Agent assignment (``/agents/{agent_id}/tools``) is built by ``agent_assignment_router``; its optional body sets the
agent's approval and execution-timeout overrides. Errors are ``ApiError`` bodies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, replace
import hashlib
import json
from typing import Annotated, Any, Literal, Protocol, TypedDict
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from typing_extensions import TypeIs

from app.api_errors import ApiError, api_error_responses
from app.authorization import AGENT_AUTHOR, authorize, resource_author
from app.endpoints.agent_assignment_routes import AgentAssignmentSpec, AgentIds, agent_assignment_router
from app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from app.endpoints.shared import (
    REQUEST_ID_LIST_MAX_ITEMS,
    TOOL_FUNCTION_CODE_MAX_CHARS,
    TOOL_SCHEMA_MAX_BYTES,
    TOOL_TEXT_MAX_CHARS,
    IntegrationDependencyRequest,
    _normalize_request_integration_dependencies,
    _uses_toolkit_integration_dependencies,
    _validate_json_object,
    _validate_network_allowlist,
    _validate_optional_id_list,
    invalidate_agent_resource_runtime_cache,
    invalidate_tenant_runtime_caches,
)
from app.endpoints.tool_permissions import has_tool_scope_for_machine
from app.middleware.auth import get_current_user
from config.settings import DEFAULT_TOOL_TIMEOUT
from framework.agent_catalog.access import visible_agent_associations
from framework.agent_tool_requirements import RequiredToolError, read_skill_dependency_graph
from framework.approval_config import ApprovalTimeoutSeconds, validate_approval_timeout_seconds
from framework.approvals.approval_statistics import ApprovalStatisticsUnavailable
from framework.audit.catalog_audit_service import record_catalog_mutation
from framework.bootstrap.tenant_tools import tenant_tools
from framework.catalog.agent_catalog_access import AgentNotConfigurable, require_configurable_agents
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.catalog_authoring.catalog_draft_service import (
    CatalogDraftAlreadyFinalized,
    assign_saved_catalog_draft,
    lock_catalog_draft,
    mark_catalog_draft_created,
    require_catalog_draft,
)
from framework.catalog_exposure import is_tool_exposed_in_catalog
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.base import AgentRef
from framework.database.catalog_assignment_reads import agent_tool_assignment_configs
from framework.database.catalog_locks import acquire_locks, tool_lock_key
from framework.database.connection import get_database
from framework.database.errors import AgentsNotFoundError, ConstraintViolation
from framework.database.session import DbSession
from framework.domain_errors import CatalogDraftError
from framework.error_codes import ErrorCode
from framework.icons.contracts import IconSelection
from framework.identity.authorization import (
    principal_can_administer_agent_resources,
    principal_can_author_agent_resources,
    principal_can_change_owned_resource,
    principal_can_see_tool,
)
from framework.identity.principal import AuthenticatedPrincipal
from framework.integrations.availability import (
    ToolIntegrationAvailabilitySnapshot,
    build_tool_integration_availability_snapshot,
    toolkit_integration_dependencies,
)
from framework.integrations.custom_api_references import CustomApiReferenceError, validate_custom_api_references
from framework.integrations.dependency_metadata import (
    ToolIntegrationDependency,
    normalize_tool_integration_dependencies,
)
from framework.integrations.tool_dependencies import parse_tool_integration_dependencies
from framework.mcp.service import McpService
from framework.models.approval_models import ApprovalStats
from framework.models.tool_data import ToolData
from framework.observability.enhanced_logger import get_logger
from framework.runtime_resources.dependencies import ResourceGraph, required_resource_names, tool_companions
from framework.security.redaction import exception_log_data, redact_text
from framework.tenant_models.tenant_llm_service import get_tenant_llm_service
from framework.tool_auth import validate_tool_execution_policy
from framework.tool_catalog import (
    BOUND_ARGUMENTS_KEY,
    CUSTOM_TOOL_SOURCE,
    LOCKED_ARGUMENTS_KEY,
    MCP_SERVER_TOOL_SOURCE,
    RUN_RESOURCE_TOOL_LABELS,
    SYSTEM_TOOL_SOURCE,
    ToolSource,
    is_default_for_new_agent,
    required_for_resource_labels,
)
from framework.tools.approval_manager import get_approval_manager
from framework.tools.approval_policy import (
    ApprovalWaiverDenied,
    require_approval_overrides_within_policy,
    workspace_approval,
)
from framework.tools.argument_locks import (
    LockableArgument,
    WorkspaceModels,
    lockable_arguments,
    resolve_workspace_models,
)
from framework.tools.custom_api_runtime import CustomApiTool
from framework.tools.history import TOOL_CONFIGURATION_DEFINITION_FIELDS, TOOL_DEFINITION_FIELDS, ToolDefinitionDocument
from framework.tools.integration_dependencies import integration_dependencies_to_dicts
from framework.tools.registry import tool_registry
from framework.tools.sandbox.discovery_errors import SandboxValidationUnavailable
from framework.tools.sandbox.registration import SandboxToolRegistrationError, resolve_sandbox_tool_registration
from framework.tools.system_values import SYSTEM_VALUES, SystemValueJsonType, SystemValueName
from framework.tools.tool import Tool
from framework.tools.tool_service import (
    _UNSET,
    ToolCatalogRow,
    ToolInUseByOtherAgents,
    ToolRevisionConflict,
    ToolService,
    tool_runtime_from_data,
    validate_stored_argument_settings,
)
from framework.utils.db_session import session_scope, write_scope
from framework.utils.display_name import resolve_tool_display_name
from framework.utils.json_types import JsonObject

logger = get_logger()

router = APIRouter(tags=["tools"])

_TOOL_ADMIN_MESSAGE = "Tenant admin permission required to access tool configuration."
_TOOL_AUTHOR_MESSAGE = "A signed-in user is required to change tools."
_TOOL_OWNER_MESSAGE = (
    "Only a tenant admin can change a tool shared with the workspace; its creator changes it only while it is private."
)
# Route gate for tool writes: a signed-in user or an agent-resource admin; a machine token also needs tools:write.
# Each route then applies its own rule: the tool's creator or an admin, or an admin only.
TOOL_WRITE_GATE = authorize(resource_author("tools:write", "tools:admin", "tools:*"), detail=_TOOL_AUTHOR_MESSAGE)
_CUSTOM_API_CREATED_VIA = "custom_api_integration"
_IGNORED_ICON_TYPE_DESCRIPTION = "Accepted and ignored; it has no effect."

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
ToolIdPath = Annotated[UUID, Path(description="The tool id")]


# =============================================================================
# MODELS
# =============================================================================


class ToolIntegrationDependencyFieldAvailabilityInfo(BaseModel):
    """Non-secret configuration state for one integration credential field."""

    field_id: str
    required: bool
    configured: bool
    source: Literal["tenant", "platform", "default", "shared", "none"]


class ToolIntegrationDependencyAvailabilityInfo(BaseModel):
    """Non-secret availability state for one tool integration dependency."""

    provider_id: str | None
    display_name: str | None = Field(
        description=(
            "The integration's display name; null for a capability dependency (provider_id null) and for a custom "
            "API reference this workspace does not define."
        )
    )
    required: bool
    visibility: Literal["catalog", "runtime"]
    configured: bool
    available: bool
    source: Literal["tenant", "platform", "default", "shared", "mixed", "none"]
    missing_fields: list[str] = Field(default_factory=list)
    missing_capabilities: list[str] = Field(default_factory=list)
    fields: list[ToolIntegrationDependencyFieldAvailabilityInfo] = Field(default_factory=list)
    capability: str | None = None
    reason_code: str | None = None
    reason: str | None = None


class ToolIntegrationAvailabilityInfo(BaseModel):
    """Non-secret availability state for a tool's catalog-visible integration dependencies."""

    tool_name: str
    available: bool
    missing_required_provider_ids: list[str] = Field(default_factory=list)
    dependencies: list[ToolIntegrationDependencyAvailabilityInfo] = Field(default_factory=list)


class ToolAssignment(BaseModel):
    """One agent's assignment of a tool: its overrides and how it was attached."""

    approval_required: bool | None = Field(
        description="The agent's approval override; null means the tool's workspace default applies."
    )
    approval_timeout: int | None = Field(description="Seconds a run waits for approval under the agent's override.")
    execution_timeout: float | None = Field(description="The agent's execution timeout override, in seconds.")
    automatically_attached: bool = Field(description="Attached because another assigned resource requires the tool.")
    required_by: list[str] = Field(description="The assigned resources that require the tool.")


class _ToolFields(CatalogResourceBase):
    runtime_issue: Literal["tool_unloadable"] | None = None

    """Fields every tool model carries."""

    kind: ToolSource = Field(description="Lifecycle owner: bundled code, an MCP server, a toolkit, or a custom tool.")
    display_name: str
    group: str | None
    tags: list[str]
    icon: str | None
    icon_variant: str | None
    icon_color: str | None
    approval_required: bool = Field(description="Workspace default: a human approves each run of the tool.")
    approval_timeout: int | None = Field(description="Seconds a run waits for approval under the workspace default.")
    revision: int
    created_by_user_id: str | None
    is_public: bool = Field(
        description="Shared with the workspace; a private tool is seen and assigned only by its creator and admins."
    )
    mcp_server_id: str | None = Field(description="The MCP server an ``mcp_server`` tool comes from.")
    mcp_server_name: str | None
    required_for: list[str] = Field(description="Agent capabilities that require the tool.")
    required_tools: list[str]
    required_skills: list[str]
    required_artifacts: list[str]
    available_during: list[str] = Field(description="Run modes that offer the tool.")
    integration_dependencies: list[dict[str, JsonValue]]
    integration_availability: ToolIntegrationAvailabilityInfo | None = Field(
        description="Non-secret readiness of the tool's integration dependencies; null when it has none."
    )
    locked_arguments: dict[str, JsonValue] = Field(
        description=(
            "Arguments the workspace fixes to a value: hidden from the agent and filled in on every run. "
            "Empty for a reader who is not a tool admin."
        )
    )
    bound_arguments: dict[str, SystemValueName] = Field(
        description=(
            "Arguments the workspace binds to a system value (see GET /tool-system-values): hidden from the agent "
            "and filled from the run on every call. Empty for a reader who is not a tool admin."
        )
    )
    lockable_arguments: list[LockableArgument] = Field(
        description=(
            "Optional model and choice arguments, each with the value used when the agent omits it. "
            "Empty for a reader who is not a tool admin."
        )
    )


class ToolSummary(_ToolFields):
    """A catalog row."""


class ToolDetail(_ToolFields):
    """A catalog row plus the tool's input schema, examples, and runtime settings."""

    parameters: dict[str, JsonValue]
    parameter_type_hints: dict[str, str]
    examples: list[dict[str, JsonValue]]
    animation_type: str | None
    timeline_source: str | None
    show_in_timeline: bool
    show_in_panel: bool
    runtime_visibility: Literal["always", "goal_mode", "direct_only"]
    execution_timeout: float | None
    auth: Literal["user", "service", "internal"] | None
    supports_async: bool
    client_dependencies: list[str]


class AgentToolSummary(_ToolFields):
    """A tool assigned to an agent."""

    assignment: ToolAssignment


class ToolAssignmentConfig(BaseModel):
    """The agent's overrides for an assigned tool; an omitted field clears that override."""

    model_config = ConfigDict(extra="forbid")

    approval_required: StrictBool | None = None
    approval_timeout: ApprovalTimeoutSeconds | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)

    @model_validator(mode="after")
    def _timeout_needs_approval(self) -> ToolAssignmentConfig:
        if self.approval_timeout is not None and self.approval_required is not True:
            raise ValueError("approval_timeout requires approval_required=true")
        return self


class _ToolDefinitionValidators(BaseModel):
    @field_validator("parameters", "args_schema", "param_descriptions", "llm_usage", check_fields=False)
    @classmethod
    def _validate_json_configs(cls, v: dict[str, Any] | None, info):
        return _validate_json_object(v, info.field_name, TOOL_SCHEMA_MAX_BYTES)

    @field_validator("param_names", check_fields=False)
    @classmethod
    def _validate_param_names(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("network_allowlist", check_fields=False)
    @classmethod
    def _validate_network_allowlist(cls, v: list[str] | None, info):
        return _validate_network_allowlist(v, info.field_name)

    @field_validator("integration_dependencies", mode="before", check_fields=False)
    @classmethod
    def _validate_integration_dependencies(cls, value: list[dict[str, Any]] | None):
        return _normalize_request_integration_dependencies(value, field_name="integration_dependencies")


class ToolDocument(_ToolDefinitionValidators):
    """Portable JavaScript/TypeScript source for the SugarBun sandbox and its declared execution requirements."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., max_length=128)
    description: str = Field(..., max_length=TOOL_TEXT_MAX_CHARS)
    function_code: str = Field(
        ...,
        max_length=TOOL_FUNCTION_CODE_MAX_CHARS,
        description="JavaScript/TypeScript source for the SugarBun sandbox",
    )
    parameters: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    group: str | None = Field(default=None, max_length=128)
    icon: IconSelection | None = Field(default=None, max_length=128)
    icon_color: str | None = Field(default=None, max_length=64)
    icon_variant: str | None = Field(default=None, max_length=64)
    animation_type: str | None = Field(default=None, max_length=64)
    timeline_source: str | None = Field(default=None, max_length=64)
    show_in_timeline: bool = True
    show_in_panel: bool = False
    approval_required: StrictBool = False
    evictable: bool = False
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool = False
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    export_name: str | None = Field(default=None, max_length=128)
    param_names: list[str] | None = None
    network_allowlist: list[str] = Field(default_factory=list)
    integration_dependencies: list[dict[str, Any]] | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)
    llm_usage: dict[str, Any] | None = None
    client_dependencies: list[str] = Field(default_factory=list)

    @field_validator("client_dependencies")
    @classmethod
    def _validate_client_dependencies(cls, v: list[str], info):
        return _validate_optional_id_list(v, info.field_name) or []


class ToolCreateRequest(ToolDocument):
    """A portable definition plus its destination review and assignments."""

    icon_type: str | None = Field(default=None, max_length=64, description=_IGNORED_ICON_TYPE_DESCRIPTION)
    permission_review_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


_DEFINITION_FIELDS = TOOL_DEFINITION_FIELDS
_SANDBOX_RUNTIME_FIELDS = (
    "export_name",
    "param_names",
    "args_schema",
    "param_descriptions",
    "network_allowlist",
    "integration_dependencies",
    "supports_async",
)


class ToolUpdateRequest(_ToolDefinitionValidators):
    """Partial update. Only custom tools accept definition fields; every tool accepts ``available``, ``is_public``,
    approval, ``locked_arguments`` and ``bound_arguments``, which only tenant admins may change."""

    model_config = ConfigDict(extra="forbid")

    available: StrictBool | None = None
    is_public: StrictBool | None = Field(
        default=None, description="Share the tool with the workspace (true) or make it private to its creator."
    )
    locked_arguments: dict[str, Any] | None = Field(
        default=None,
        description="Replaces the whole map of arguments fixed to a value; {} removes every lock.",
    )
    bound_arguments: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Replaces the whole map of arguments bound to a system value name (GET /tool-system-values); "
            "{} removes every binding. An argument cannot be both fixed and bound."
        ),
    )
    approval_required: StrictBool | None = Field(
        default=None,
        description="Sets the workspace approval default together with approval_timeout (omitted means no timeout).",
    )
    approval_timeout: ApprovalTimeoutSeconds | None = None
    expected_revision: int | None = Field(default=None, ge=1)

    description: str | None = Field(default=None, max_length=TOOL_TEXT_MAX_CHARS)
    function_code: str | None = Field(default=None, max_length=TOOL_FUNCTION_CODE_MAX_CHARS)
    parameters: dict[str, Any] | None = None
    tags: list[str] | None = None
    group: str | None = Field(default=None, max_length=128)
    icon: IconSelection | None = Field(default=None, max_length=128)
    icon_type: str | None = Field(default=None, max_length=64, description=_IGNORED_ICON_TYPE_DESCRIPTION)
    icon_color: str | None = Field(default=None, max_length=64)
    icon_variant: str | None = Field(default=None, max_length=64)
    animation_type: str | None = Field(default=None, max_length=64)
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    export_name: str | None = Field(default=None, max_length=128)
    param_names: list[str] | None = None
    network_allowlist: list[str] | None = None
    integration_dependencies: list[dict[str, Any]] | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)
    evictable: bool | None = None
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool | None = None
    llm_usage: dict[str, Any] | None = None
    client_dependencies: list[str] | None = None

    @field_validator("client_dependencies")
    @classmethod
    def _validate_client_dependencies(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @model_validator(mode="after")
    def _validate_change(self) -> ToolUpdateRequest:
        if not self.model_fields_set - {"expected_revision", "icon_type"}:
            raise ValueError("At least one tool field change must be provided")
        if "approval_timeout" in self.model_fields_set and self.approval_required is not True:
            raise ValueError("approval_timeout requires approval_required=true")
        if "approval_required" in self.model_fields_set and self.approval_required is None:
            raise ValueError("approval_required must be a boolean")
        if "locked_arguments" in self.model_fields_set and self.locked_arguments is None:
            raise ValueError("locked_arguments must be an object; {} removes every lock")
        if "bound_arguments" in self.model_fields_set and self.bound_arguments is None:
            raise ValueError("bound_arguments must be an object; {} removes every binding")
        if "is_public" in self.model_fields_set and self.is_public is None:
            raise ValueError("is_public must be a boolean")
        return self

    @property
    def changes_definition(self) -> bool:
        return bool(self.model_fields_set & set(_DEFINITION_FIELDS))

    @property
    def changes_approval(self) -> bool:
        return bool(self.model_fields_set & {"approval_required", "approval_timeout"})

    @property
    def changes_argument_settings(self) -> bool:
        return bool(self.model_fields_set & {"locked_arguments", "bound_arguments"})


class ToolValidationIssue(BaseModel):
    field: str
    message: str


class ToolPermissionReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fingerprint: str
    network_hosts: list[str]
    integrations: list[IntegrationDependencyRequest]
    parameters: list[str]
    execution_timeout: float
    approval_required: bool


class ToolValidation(BaseModel):
    """Whether a custom tool draft would be accepted by ``POST /tools``; nothing is run or saved."""

    valid: bool
    errors: list[ToolValidationIssue]
    sandbox_unavailable: bool = Field(description="The sandbox that checks the code could not be reached.")
    message: str | None
    permissions: ToolPermissionReview | None = None


class ToolApprovalStats(BaseModel):
    """How runs of the tool fared at the approval step."""

    tool_id: str
    total_requests: int
    approved_count: int
    denied_count: int
    timeout_count: int
    cancelled_count: int
    orphaned_count: int
    success_rate: float
    avg_response_time: float


# =============================================================================
# AUTHORIZATION AND ERRORS
# =============================================================================


def _permission_denied(message: str = _TOOL_ADMIN_MESSAGE) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_ACCESS_DENIED, message)


async def _require_tool_admin(current_user: AuthenticatedPrincipal) -> None:
    if not principal_can_administer_agent_resources(current_user):
        raise _permission_denied()


async def _require_tool_reader(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    """Signed-in users read the tools visible to them; unavailable tools need a tool admin."""
    if include_unavailable:
        await _require_tool_admin(current_user)
    elif not principal_can_author_agent_resources(current_user):
        raise _permission_denied()


def _tool_is_visible(current_user: AuthenticatedPrincipal, tool: ToolData | ToolCatalogRow) -> bool:
    return principal_can_see_tool(
        current_user, available=tool.available, is_public=tool.is_public, created_by_user_id=tool.created_by_user_id
    )


def _can_change_tool(current_user: AuthenticatedPrincipal, tool: ToolData | ToolCatalogRow) -> bool:
    """Whether the caller may change, restore, export or delete the tool: a tenant admin, or its creator while it is
    private (a machine also needs tools:write)."""
    owner = None if tool.is_public else tool.created_by_user_id
    return principal_can_change_owned_resource(current_user, owner) and has_tool_scope_for_machine(
        current_user, "tools:write"
    )


def _require_tool_change(current_user: AuthenticatedPrincipal, tool: ToolData) -> None:
    if not _can_change_tool(current_user, tool):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_CHANGE_FORBIDDEN, _TOOL_OWNER_MESSAGE)


async def _require_visible_tool(
    tool_id: UUID, current_user: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> ToolData:
    """An unarchived, catalog-exposed tool the caller can see; any other id is ``tool_not_found``."""
    tool = await _require_tool(tool_id, session=session)
    if not _tool_is_visible(current_user, tool):
        raise _tool_not_found(tool_id)
    return tool


async def _require_tool_write(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for workspace availability, sharing and argument settings."""
    if not (
        principal_can_administer_agent_resources(current_user)
        and has_tool_scope_for_machine(current_user, "tools:write")
    ):
        raise _permission_denied()


async def _require_tool_approval_write(current_user: AuthenticatedPrincipal) -> None:
    if not (
        principal_can_administer_agent_resources(current_user)
        and has_tool_scope_for_machine(current_user, "tools:approve-config")
    ):
        raise _permission_denied()


_APPROVAL_WAIVER_MESSAGE = (
    "Only a tenant admin can let a tool run without approval; save it with approval_required=true and ask an admin "
    "to waive it."
)
_INTEGRATIONS_MESSAGE = (
    "Only a tenant admin can set a tool's integration_dependencies, which run it with the workspace's saved "
    "credentials; save the tool without them and ask an admin to add them."
)

_INTEGRATION_CODE_MESSAGE = (
    "Only a tenant admin can change the code of a tool with integration_dependencies or restore one of its versions, "
    "because that code runs with the workspace's saved credentials."
)


def _require_integration_dependencies_unchanged(
    current_user: AuthenticatedPrincipal, proposed: Sequence[Mapping[str, Any]], *, stored: Sequence[Mapping[str, Any]]
) -> None:
    """Only a tenant admin declares or changes the integrations a tool calls with workspace credentials; anyone may
    keep the ones an admin set."""
    if list(proposed) != list(stored) and not principal_can_administer_agent_resources(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_INTEGRATIONS_FORBIDDEN, _INTEGRATIONS_MESSAGE)


def _tool_not_found(tool_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND, ErrorCode.TOOL_NOT_FOUND, f"Tool '{tool_id}' not found.", {"tool_id": str(tool_id)}
    )


def _tool_required(exc: RequiredToolError) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.TOOL_REQUIRED, str(exc))


def _tool_validation_issues(exc: ValidationError) -> list[ToolValidationIssue]:
    return [
        ToolValidationIssue(
            field=".".join(str(part) for part in error["loc"]),
            message=redact_text(error["msg"], max_chars=500),
        )
        for error in exc.errors(include_input=False, include_url=False)
    ]


def _tool_invalid(message: str, *, field: str | None = None) -> ApiError:
    return ApiError(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        ErrorCode.TOOL_INVALID,
        redact_text(message, max_chars=500),
        {"field": field} if field is not None else None,
    )


def _is_custom_api_tool(tool: ToolData | ToolCatalogRow) -> bool:
    if isinstance(tool, ToolCatalogRow):
        return tool.is_custom_api
    return (tool.metadata or {}).get("created_via") == _CUSTOM_API_CREATED_VIA


def _is_editable_kind(tool: ToolData | ToolCatalogRow) -> bool:
    """Custom tools authored here; integration-managed custom API operations are edited by their integration."""
    return tool.source == CUSTOM_TOOL_SOURCE and not _is_custom_api_tool(tool)


async def _require_tool(tool_id: UUID, *, session: DbSession | None = None) -> ToolData:
    """An unarchived, catalog-exposed tool row."""
    tool = await ToolService.get_tool(str(tool_id), session=session)
    if tool is None or tool.archived_at is not None or not is_tool_exposed_in_catalog(tool.name):
        raise _tool_not_found(tool_id)
    return tool


async def _sync_system_tools() -> None:
    """Converge decorator-defined system tools into the tenant catalog before an admin read or write."""
    await tenant_tools.ensure_system_tools_synced_to_db(await get_database(), raise_on_error=False)


# =============================================================================
# RESPONSE BUILDING
# =============================================================================


def _mcp_server_id(row: ToolCatalogRow | ToolData) -> str | None:
    if row.source != MCP_SERVER_TOOL_SOURCE:
        return None
    mcp_config = row.configuration.get("mcp")
    if not isinstance(mcp_config, dict) or not isinstance(mcp_config.get("server_id"), str):
        raise RuntimeError(f"tools.configuration.mcp.server_id for tool '{row.name}' must be a string")
    return mcp_config["server_id"]


async def _mcp_server_names(rows: Sequence[ToolCatalogRow], *, session: DbSession) -> dict[str, str]:
    """``{server_id: display_name}`` when any row is an MCP tool; read last on a lease (it fails open)."""
    if not any(row.source == MCP_SERVER_TOOL_SOURCE for row in rows):
        return {}
    try:
        return await McpService.list_server_display_names(session=session)
    except Exception as exc:  # noqa: BLE001 - display enrichment must never break the tool catalog
        logger.warning(
            "Could not resolve MCP server names for tool catalog",
            event="tool_catalog.mcp_server_names.resolve_failed",
            data=exception_log_data(exc),
            exc_info=True,
        )
        return {}


def _tool_fields(
    row: ToolCatalogRow,
    *,
    agents: list[AgentRef],
    graph: ResourceGraph,
    server_names: dict[str, str],
    editable: bool,
    dependencies: _CatalogToolDependencies,
    integrations: ToolIntegrationAvailabilitySnapshot,
    workspace_models: WorkspaceModels | None,
    shows_locks: bool,
) -> dict[str, Any]:
    """The ``_ToolFields`` of one catalog row, read from the registered runtime tool when there is one.

    ``shows_locks`` is whether the reader is a tool admin: locked values are workspace settings the agent's runs
    never show their users, so any other reader receives no lock fields.
    """
    runtime = tool_registry.get_tool(row.name)
    config = row.configuration
    locked_arguments = config.get(LOCKED_ARGUMENTS_KEY, {}) if shows_locks else {}
    bound_arguments = config.get(BOUND_ARGUMENTS_KEY, {}) if shows_locks else {}
    if row.is_custom_api:
        label, group, tags, icon, icon_variant, icon_color = (
            None,
            CustomApiTool.CATALOG_GROUP,
            [],
            CustomApiTool.CATALOG_ICON,
            None,
            None,
        )
    else:
        label, group, tags, icon, icon_variant, icon_color = (
            config.get("display_name"),
            config.get("group", "MCP" if row.source == MCP_SERVER_TOOL_SOURCE else None),
            config.get("tags"),
            config.get("icon"),
            config.get("icon_variant"),
            config.get("icon_color"),
        )
    approval = workspace_approval(row)
    server_id = _mcp_server_id(row)
    return {
        "id": row.id,
        "name": row.name,
        "description": (row.description or "") if runtime is None else (getattr(runtime, "description", None) or ""),
        "source": "system" if row.source == SYSTEM_TOOL_SOURCE else "custom",
        "kind": row.source,
        "available": row.available,
        "runtime_issue": row.runtime_issue,
        "editable": editable and _is_editable_kind(row),
        "default_for_new_agent": is_default_for_new_agent(row.name),
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "display_name": resolve_tool_display_name(name=row.name, decorator_label=getattr(runtime, "label", label)),
        "group": getattr(runtime, "group", group),
        "tags": list(getattr(runtime, "tags", tags) or []),
        "icon": getattr(runtime, "icon", icon or Tool._default_icon),
        "icon_variant": getattr(runtime, "icon_variant", icon_variant),
        "icon_color": getattr(runtime, "icon_color", icon_color),
        "approval_required": approval is not None,
        "approval_timeout": None if approval is None else approval.timeout_seconds,
        "revision": row.revision,
        "created_by_user_id": row.created_by_user_id,
        "is_public": row.is_public,
        "mcp_server_id": server_id,
        "mcp_server_name": None if server_id is None else server_names.get(server_id),
        "required_for": list(required_for_resource_labels(row.name)),
        "required_tools": list(tool_companions().get(row.name, ())),
        "required_skills": required_resource_names("tool", row.name, "skill", graph=graph),
        "required_artifacts": required_resource_names("tool", row.name, "artifact", graph=graph),
        "available_during": list(RUN_RESOURCE_TOOL_LABELS.get(row.name, ())),
        "integration_dependencies": dependencies.payload,
        "integration_availability": _integration_availability(dependencies, integrations),
        "locked_arguments": locked_arguments,
        "bound_arguments": bound_arguments,
        "lockable_arguments": (
            lockable_arguments(runtime, locked_arguments, workspace_models)
            if runtime is not None and workspace_models is not None
            else []
        ),
    }


async def _workspace_models(current_user: AuthenticatedPrincipal, *, session: DbSession) -> WorkspaceModels:
    """The models a run fills into a tool's unset model arguments and the image models a lock may fix, from one read
    of the tenant model policy."""
    policy = await get_tenant_llm_service().get_model_policy(current_user.tenant_name, session=session)
    return await resolve_workspace_models(current_user.tenant_name, principal=current_user, policy=policy)


# Tools are a tenant configuration catalog (system, custom, toolkit and MCP tools); the cap bounds the response.
TOOL_LIST_LIMIT = 500
# The code-defined system values a tool argument can bind to.
SYSTEM_VALUE_LIST_LIMIT = 100


async def _load_summaries(
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool,
    name: str | None = None,
    tool_ids: list[str] | None = None,
    limit: int | None = None,
    session: DbSession | None = None,
) -> list[ToolSummary]:
    """Summaries of the catalog tools the caller can see, with their visible agents, in one read; at most ``limit``
    tools."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = [
            row
            for row in await ToolService.list_catalog_metadata(
                include_unavailable=include_unavailable, session=scoped, tool_ids=tool_ids, name=name
            )
            if is_tool_exposed_in_catalog(row.name)
            and not _is_unlisted_row(row)
            and _tool_is_visible(current_user, row)
        ][:limit]
        agents_by_tool = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_tool([row.id for row in rows], session=scoped),
            principal=current_user,
        )
        graph = await read_skill_dependency_graph(scoped)
        shows_locks = principal_can_administer_agent_resources(current_user)
        workspace_models = await _workspace_models(current_user, session=scoped) if shows_locks else None
        server_names = await _mcp_server_names(rows, session=scoped)
    dependencies = [_catalog_tool_dependencies(row) for row in rows]
    integrations = await _integration_snapshot(dependencies)
    summaries = [
        ToolSummary(
            **_tool_fields(
                row,
                agents=agents_by_tool[row.id],
                graph=graph,
                server_names=server_names,
                editable=_can_change_tool(current_user, row),
                dependencies=tool_dependencies,
                integrations=integrations,
                workspace_models=workspace_models,
                shows_locks=shows_locks,
            )
        )
        for row, tool_dependencies in zip(rows, dependencies, strict=True)
    ]
    return sorted(summaries, key=lambda tool: tool.display_name.lower())


def _is_unlisted_row(row: ToolCatalogRow) -> bool:
    """A system row whose code is not registered in this process (convergence archives it on the next sync), or an
    MCP tool its server no longer offers (it returns when the server offers it again)."""
    if row.source == SYSTEM_TOOL_SOURCE:
        return tool_registry.get_tool(row.name) is None
    return row.source == MCP_SERVER_TOOL_SOURCE and row.configuration["mcp"]["catalog_status"] != "active"


def _runtime_tool(tool: ToolData) -> Tool:
    runtime = tool_registry.get_tool(tool.name)
    if runtime is not None:
        return runtime
    if tool.source == SYSTEM_TOOL_SOURCE:
        raise _tool_not_found(tool.id)
    try:
        return tool_runtime_from_data(tool)
    except ValueError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_UNLOADABLE,
            f"Tool '{tool.name}' cannot be loaded: {redact_text(str(exc), max_chars=500)}",
        ) from exc


def _parameter_type_hints(tool: Tool) -> dict[str, str]:
    hints = getattr(tool, "parameter_type_hints", None)
    if hints is None:
        return {}
    if not isinstance(hints, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in hints.items()):
        raise RuntimeError(f"tool.parameter_type_hints for tool '{tool.name}' must be a string map")
    return dict(hints)


@dataclass(frozen=True)
class _CatalogToolDependencies:
    """One catalog tool's integration dependencies and their response payload."""

    name: str
    integration_dependencies: tuple[ToolIntegrationDependency, ...]
    payload: list[dict[str, Any]]


def _catalog_tool_dependencies(row: ToolCatalogRow) -> _CatalogToolDependencies:
    """Declared by the registered code tool, else persisted on the row in either the toolkit or the provider form."""
    runtime = tool_registry.get_tool(row.name)
    if runtime is not None:
        declared = runtime.integration_dependencies
        return _CatalogToolDependencies(row.name, declared, integration_dependencies_to_dicts(declared))
    entries = row.configuration.get("integration_dependencies", [])
    if entries and "integration_id" in entries[0]:
        parsed = parse_tool_integration_dependencies(row.name, entries)
        return _CatalogToolDependencies(
            row.name,
            toolkit_integration_dependencies(parsed, include_runtime_only=True),
            [{"integration_id": entry.integration_id, "mode": entry.mode.value} for entry in parsed],
        )
    declared = normalize_tool_integration_dependencies(entries, owner_label=f"Tool {row.name!r}")
    return _CatalogToolDependencies(row.name, declared, integration_dependencies_to_dicts(declared))


async def _integration_snapshot(
    dependencies: Sequence[_CatalogToolDependencies],
) -> ToolIntegrationAvailabilitySnapshot:
    """Catalog-visible integration state for every listed tool, resolved once per distinct dependency."""
    return await build_tool_integration_availability_snapshot(
        [tool for tool in dependencies if tool.integration_dependencies], include_runtime_only=False
    )


def _integration_availability(
    dependencies: _CatalogToolDependencies, integrations: ToolIntegrationAvailabilitySnapshot
) -> dict[str, Any] | None:
    """Catalog-visible integration readiness; a failed lookup leaves the rest of the tool visible."""
    if not dependencies.integration_dependencies:
        return None
    try:
        availability = integrations.for_tool(dependencies.name)
    except Exception as exc:  # noqa: BLE001 - catalog metadata must remain visible if availability lookup fails.
        logger.warning(
            f"Could not resolve integration availability for tool '{dependencies.name}': "
            f"{redact_text(str(exc), max_chars=500)}",
            event="tool_catalog.integration_availability_lookup_failed",
            data={"tool_name": dependencies.name, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return None
    return availability.to_dict() if availability.dependencies else None


class _ToolWithExamples(Protocol):
    """A runtime tool that publishes call examples; the detail view keeps them only when they form a list."""

    def get_examples(self) -> object: ...


def _offers_examples(tool: object) -> TypeIs[_ToolWithExamples]:
    return callable(getattr(tool, "get_examples", None))


async def _tool_detail(
    tool: ToolData, current_user: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> ToolDetail:
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = await ToolService.list_catalog_metadata(include_unavailable=True, session=scoped, tool_ids=[tool.id])
        if not rows or not _tool_is_visible(current_user, rows[0]):
            raise _tool_not_found(tool.id)
        row = rows[0]
        agents_by_tool = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_tool([row.id], session=scoped), principal=current_user
        )
        graph = await read_skill_dependency_graph(scoped)
        shows_locks = principal_can_administer_agent_resources(current_user)
        workspace_models = await _workspace_models(current_user, session=scoped) if shows_locks else None
        server_names = await _mcp_server_names(rows, session=scoped)
    runtime = _runtime_tool(tool)
    examples = runtime.get_examples() if _offers_examples(runtime) else []
    execution_timeout = getattr(runtime, "execution_timeout", None)
    dependencies = _catalog_tool_dependencies(row)
    return ToolDetail(
        **_tool_fields(
            row,
            agents=agents_by_tool[row.id],
            graph=graph,
            server_names=server_names,
            editable=_can_change_tool(current_user, row),
            dependencies=dependencies,
            integrations=await _integration_snapshot([dependencies]),
            workspace_models=workspace_models,
            shows_locks=shows_locks,
        ),
        # The runtime caches its OpenAI schema; copy it so a response mutation cannot reach the cache.
        parameters=copy.deepcopy(getattr(runtime, "input_schema_openai", None) or {}),
        parameter_type_hints=_parameter_type_hints(runtime),
        examples=examples if isinstance(examples, list) else [],
        animation_type=getattr(runtime, "animation_type", None),
        timeline_source=getattr(runtime, "timeline_source", None),
        show_in_timeline=getattr(runtime, "show_in_timeline", True),
        show_in_panel=getattr(runtime, "show_in_panel", False),
        runtime_visibility=getattr(runtime, "runtime_visibility", "always"),
        execution_timeout=None if execution_timeout is None else float(execution_timeout),
        auth=getattr(runtime, "auth", None),
        supports_async=getattr(runtime, "supports_async", False),
        client_dependencies=list(getattr(runtime, "client_dependencies", ()) or []),
    )


# =============================================================================
# CUSTOM TOOL DEFINITIONS
# =============================================================================


def _js_integration_dependencies_shape_error(deps: list[dict[str, Any]]) -> str:
    """Explain the toolkit integration_dependencies contract for JavaScript tools."""
    optional_note = (
        "integration_dependencies are optional; omit them or pass [] when the tool does not call "
        "external services (for example a pure date utility). "
    )
    first = deps[0] if deps and isinstance(deps[0], dict) else {}
    if "provider_id" in first:
        provider_id = first.get("provider_id")
        capability = first.get("capability")
        suggested_id = provider_id if isinstance(provider_id, str) and provider_id.strip() else "perplexity"
        received = f'{{"provider_id": {provider_id!r}, "capability": {capability!r}}}'
        expected = f'[{{"integration_id": "{suggested_id}", "mode": "required"}}]'
        return (
            optional_note
            + "When you do declare dependencies, JavaScript tools use a different shape than Python tools. "
            f"Received provider-style entry {received}; expected toolkit-style entries like {expected}. "
            "Valid mode values are required, optional, and runtime_only. "
            "You can also declare dependencies in JSDoc with "
            "@integrationDependencies.<integration_id> required."
        )
    return (
        optional_note + 'When provided, integration_dependencies entries must include "integration_id" and "mode", '
        'for example [{"integration_id": "perplexity", "mode": "required"}]. '
        "Valid mode values are required, optional, and runtime_only."
    )


def _integration_dependencies_payload(deps: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    if not deps:
        return []
    if not _uses_toolkit_integration_dependencies(deps):
        raise _tool_invalid(_js_integration_dependencies_shape_error(deps), field="integration_dependencies")
    try:
        validated = [IntegrationDependencyRequest.model_validate(entry) for entry in deps]
    except ValidationError as exc:
        detail = "; ".join(f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors())
        raise _tool_invalid(
            f"Invalid integration_dependencies for JavaScript tools: {detail}", field="integration_dependencies"
        ) from exc
    return [{"integration_id": entry.integration_id, "mode": entry.mode} for entry in validated]


class SandboxRuntimeConfiguration(TypedDict):
    """The sandbox runtime fields of a tool's stored configuration, as resolved from its code."""

    sandbox_mode: str
    export_name: str
    param_names: list[str]
    args_schema: JsonObject
    param_descriptions: dict[str, str]
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    supports_async: bool


def resolve_sandbox_runtime(
    *,
    name: str,
    description: str,
    function_code: str,
    sandbox_mode: str,
    export_name: str | None,
    param_names: list[str] | None,
    args_schema: JsonObject | None,
    param_descriptions: dict[str, str] | None,
    integration_dependencies: list[JsonObject] | None,
    network_allowlist: list[str] | None,
    supports_async: bool,
    single_export: bool = False,
) -> SandboxRuntimeConfiguration:
    """Discover and validate a JavaScript tool's export, schema, and sandbox settings without running it."""

    try:
        resolved = resolve_sandbox_tool_registration(
            name=name,
            description=description,
            function_code=function_code,
            sandbox_mode=sandbox_mode,
            export_name=export_name,
            param_names=param_names,
            args_schema=args_schema,
            param_descriptions=param_descriptions,
            integration_dependencies=_integration_dependencies_payload(integration_dependencies),
            network_allowlist=network_allowlist or [],
            supports_async=supports_async,
            single_export=single_export,
        )
    except SandboxValidationUnavailable as exc:
        logger.warning(
            "Sandbox tool validation unavailable", event="tools.sandbox_validation_unavailable", exc_info=True
        )
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.TOOL_SANDBOX_UNAVAILABLE,
            "Tool validation is unavailable because the sandbox runtime is unavailable. Please retry shortly.",
        ) from exc
    except SandboxToolRegistrationError as exc:
        raise _tool_invalid(str(exc), field=exc.field) from exc
    return {
        "sandbox_mode": resolved.sandbox_mode,
        "export_name": resolved.export_name,
        "param_names": resolved.param_names,
        "args_schema": resolved.args_schema,
        "param_descriptions": resolved.param_descriptions,
        "integration_dependencies": resolved.integration_dependencies,
        "network_allowlist": resolved.network_allowlist,
        "supports_async": resolved.supports_async,
    }


def _definition_patch(tool: ToolData, request: ToolUpdateRequest) -> tuple[Any, Any, dict[str, Any]]:
    """``(description, function_code, configuration_patch)`` for ``ToolService.update_tool``.

    ``description`` and ``function_code`` are the ``_UNSET`` sentinel when the request omits them; a sandbox runtime
    change re-resolves the export and schema from the effective code.
    """

    update = {key: getattr(request, key) for key in request.model_fields_set & set(_DEFINITION_FIELDS)}
    description = update.pop("description", _UNSET)
    function_code = update.pop("function_code", _UNSET)
    # A null dependency list leaves the stored list unchanged; [] clears it.
    for key in ("client_dependencies", "integration_dependencies"):
        if key in update and update[key] is None:
            del update[key]

    existing = dict(tool.configuration or {})
    # The runtime is server-owned: a tool is SugarBun unless it is a legacy Python row.
    effective_sandbox_mode = existing.get("sandbox_mode")
    if effective_sandbox_mode != "sugarbun" and (
        function_code is not _UNSET or any(key in update for key in _SANDBOX_RUNTIME_FIELDS)
    ):
        raise _tool_invalid(
            "Legacy Python tools must be recreated as JavaScript tools before runtime fields can be edited"
        )
    effective_code = tool.function_code or "" if function_code is _UNSET else function_code or ""
    if effective_sandbox_mode == "sugarbun" and effective_code.strip():
        args_schema = update.get("args_schema")
        if "args_schema" not in update and function_code is _UNSET:
            args_schema = existing.get("args_schema")
        update.update(
            resolve_sandbox_runtime(
                name=tool.name,
                description=(tool.description or "") if description is _UNSET else (description or ""),
                function_code=effective_code,
                sandbox_mode="sugarbun",
                export_name=update.get("export_name", existing.get("export_name")),
                param_names=update.get("param_names", existing.get("param_names")),
                args_schema=args_schema,
                param_descriptions=update.get("param_descriptions", existing.get("param_descriptions")),
                integration_dependencies=update.get(
                    "integration_dependencies", list(existing.get("integration_dependencies") or [])
                ),
                network_allowlist=update.get("network_allowlist", existing.get("network_allowlist")),
                supports_async=bool(update.get("supports_async", existing.get("supports_async", False))),
            )
        )
    return description, function_code, update


# =============================================================================
# CATALOG ROUTES
# =============================================================================


class ToolSystemValue(BaseModel):
    """A value a workspace can bind a tool argument to; the run fills it in and the agent never sees it."""

    name: SystemValueName = Field(description="The name a tool's bound_arguments map uses.")
    label: str = Field(description="What a person reading a call's input sees in place of the value.")
    description: str
    json_type: SystemValueJsonType = Field(description="The JSON type of every value it fills in.")


@router.get(
    "/tool-system-values",
    summary="List the system values a tool argument can be bound to",
    response_model=list[ToolSystemValue],
    responses=api_error_responses(403),
)
async def list_tool_system_values(
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=SYSTEM_VALUE_LIST_LIMIT, description="Most system values to return")
    ] = SYSTEM_VALUE_LIST_LIMIT,
) -> list[ToolSystemValue]:
    """Any tool author reads the catalog; binding an argument to a value remains a tenant-admin setting."""
    await _require_tool_reader(current_user, include_unavailable=False)
    return [
        ToolSystemValue(name=value.name, label=value.label, description=value.description, json_type=value.json_type)
        for value in SYSTEM_VALUES[:limit]
    ]


@router.get(
    "/tools",
    summary="List tools",
    response_model=list[ToolSummary],
    responses=api_error_responses(403),
)
async def list_catalog_tools(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include tools unavailable in this workspace")] = False,
    name: Annotated[str | None, Query(min_length=1, max_length=128, description="Only the tool with this name")] = None,
    limit: Annotated[int, Query(ge=1, le=TOOL_LIST_LIMIT, description="Most tools to return")] = TOOL_LIST_LIMIT,
) -> list[ToolSummary]:
    """The tools the caller can see: shared tools, plus a signed-in user's own private tools; admins see all."""
    await _require_tool_reader(current_user, include_unavailable)
    await _sync_system_tools()
    return await _load_summaries(current_user, include_unavailable=include_unavailable, name=name, limit=limit)


@router.post(
    "/tools/validate",
    summary="Check a custom tool draft without saving it",
    response_model=ToolValidation,
    responses=api_error_responses(403),
    dependencies=[TOOL_WRITE_GATE],
)
async def validate_tool_draft(draft: dict[str, JsonValue], current_user: CurrentUser) -> ToolValidation:
    """Validate a ``POST /tools`` body and its code's export and schema; invalid drafts return ``valid=false``."""
    try:
        request = ToolCreateRequest.model_validate(draft)
    except ValidationError as exc:
        return ToolValidation(
            valid=False,
            errors=_tool_validation_issues(exc),
            sandbox_unavailable=False,
            message=None,
        )
    try:
        resolved = await asyncio.to_thread(resolve_sandbox_runtime, **_sandbox_runtime_arguments(request))
        await validate_custom_api_references(resolved["integration_dependencies"])
    except (CustomApiReferenceError, ApiError) as exc:
        error = (
            _tool_invalid(str(exc), field="integration_dependencies")
            if isinstance(exc, CustomApiReferenceError)
            else exc
        )
        if error.code == "tool_sandbox_unavailable":
            return ToolValidation(valid=False, errors=[], sandbox_unavailable=True, message=error.message)
        if error.code != "tool_invalid":
            raise
        field = (error.details or {}).get("field")
        if not isinstance(field, str):
            raise
        return ToolValidation(
            valid=False,
            errors=[ToolValidationIssue(field=field, message=error.message)],
            sandbox_unavailable=False,
            message=None,
        )
    return ToolValidation(
        valid=True,
        errors=[],
        sandbox_unavailable=False,
        message=None,
        permissions=_permission_review(request, resolved, current_user),
    )


def _permission_review(
    request: ToolCreateRequest, resolved: SandboxRuntimeConfiguration, current_user: AuthenticatedPrincipal
) -> ToolPermissionReview:
    """The permissions a new tool is created with. Omitting ``approval_required`` asks for approval when the tool
    reaches the network or the author is not a tenant admin, who alone may waive it."""
    definition = request.model_dump(mode="json", exclude={"permission_review_fingerprint", "agent_ids"})
    approval_required = request.approval_required
    if "approval_required" not in request.model_fields_set and (
        resolved["network_allowlist"] or not principal_can_administer_agent_resources(current_user)
    ):
        approval_required = True
    fingerprint = hashlib.sha256(
        json.dumps(
            {"definition": definition, "resolved": resolved, "approval_required": approval_required},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return ToolPermissionReview(
        fingerprint=fingerprint,
        network_hosts=resolved["network_allowlist"],
        integrations=[IntegrationDependencyRequest.model_validate(dep) for dep in resolved["integration_dependencies"]],
        parameters=resolved["param_names"],
        execution_timeout=request.execution_timeout if request.execution_timeout is not None else DEFAULT_TOOL_TIMEOUT,
        approval_required=approval_required,
    )


def _sandbox_runtime_arguments(request: ToolCreateRequest) -> dict[str, Any]:
    try:
        validate_tool_execution_policy(tool_name=request.name, auth=request.auth, supports_async=request.supports_async)
    except ValueError as exc:
        raise _tool_invalid(str(exc), field="auth") from exc
    return {
        "name": request.name,
        "description": request.description,
        "function_code": request.function_code,
        "sandbox_mode": "sugarbun",
        "export_name": request.export_name,
        "param_names": request.param_names,
        "args_schema": request.args_schema,
        "param_descriptions": request.param_descriptions,
        "integration_dependencies": request.integration_dependencies,
        "network_allowlist": request.network_allowlist,
        "supports_async": request.supports_async,
        "single_export": True,
    }


@router.get(
    "/tools/{tool_id}",
    summary="Get a tool",
    response_model=ToolDetail,
    responses=api_error_responses(403, 404, 409),
)
async def get_tool_detail(tool_id: ToolIdPath, current_user: CurrentUser) -> ToolDetail:
    await _require_tool_reader(current_user, include_unavailable=False)
    await _sync_system_tools()
    return await _tool_detail(await _require_visible_tool(tool_id, current_user), current_user)


@router.get(
    "/tools/{tool_id}/export",
    summary="Export a custom tool definition",
    response_model=ToolDocument,
    responses=api_error_responses(403, 404, 409),
)
async def export_tool(tool_id: ToolIdPath, current_user: CurrentUser) -> ToolDocument:
    """Export authored source for the tool's creator or an admin, without destination grants or review receipts."""
    await _require_tool_reader(current_user, include_unavailable=False)
    tool = await _require_visible_tool(tool_id, current_user)
    _require_tool_change(current_user, tool)
    if not _is_editable_kind(tool):
        raise ApiError(409, ErrorCode.TOOL_NOT_PORTABLE, "Only authored custom tools can be exported.")
    config = tool.configuration
    if config.get(LOCKED_ARGUMENTS_KEY) or config.get(BOUND_ARGUMENTS_KEY):
        raise ApiError(
            409, ErrorCode.TOOL_NOT_PORTABLE, "Tool argument bindings cannot be transferred to another catalog."
        )
    return ToolDocument.model_validate(
        {
            **{key: value for key, value in config.items() if key in ToolDocument.model_fields},
            "name": tool.name,
            "description": tool.description,
            "function_code": tool.function_code,
            "approval_required": config.get("require_approval", False),
        }
    )


@router.post(
    "/tools",
    summary="Create a custom tool",
    status_code=status.HTTP_201_CREATED,
    response_model=ToolDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
    dependencies=[TOOL_WRITE_GATE],
)
async def create_tool(request: ToolCreateRequest, current_user: CurrentUser) -> ToolDetail:
    return await _create_tool(request, current_user)


class ToolFromDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=1, max_length=255)
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)
    permission_review_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@router.post(
    "/tools/from-draft",
    response_model=ToolDetail,
    status_code=201,
    responses=api_error_responses(403, 404, 409, 422, 503),
    dependencies=[TOOL_WRITE_GATE],
)
async def create_tool_from_draft(request: ToolFromDraftRequest, current_user: CurrentUser) -> ToolDetail:
    try:
        draft = await require_catalog_draft(request.draft_id, "tool", current_user.user_id)
        saved_id = await assign_saved_catalog_draft(
            request.draft_id, "tool", draft.content, request.agent_ids, current_user
        )
        if saved_id is not None:
            await invalidate_tenant_runtime_caches(tools=True, operation="tool draft assignment")
            return await _tool_detail(await _require_tool(UUID(saved_id)), current_user)
        if request.permission_review_fingerprint is None:
            raise ApiError(409, ErrorCode.TOOL_PERMISSION_REVIEW_REQUIRED, "Review the tool permissions before saving.")
        definition = ToolCreateRequest.model_validate(
            {
                **draft.content,
                "agent_ids": request.agent_ids,
                "permission_review_fingerprint": request.permission_review_fingerprint,
            }
        )
        return await _create_tool(definition, current_user, draft_id=request.draft_id, draft_content=draft.content)
    except AgentsNotFoundError as exc:
        raise ApiError(
            404, ErrorCode.AGENT_NOT_FOUND, "Selected agent does not exist.", {"agent_ids": list(exc.agent_ids)}
        ) from exc
    except AgentNotConfigurable as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_CONFIGURATION_FORBIDDEN, str(exc)) from exc
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.CATALOG_DRAFT_CONFLICT, str(exc)) from exc
    except ValidationError as exc:
        issue = _tool_validation_issues(exc)[0]
        raise _tool_invalid(issue.message, field=issue.field) from exc


async def _create_tool(
    request: ToolCreateRequest,
    current_user: CurrentUser,
    *,
    draft_id: str | None = None,
    draft_content: dict[str, Any] | None = None,
) -> ToolDetail:
    """Create a custom tool and assign it to ``agent_ids`` atomically: an unknown agent, or one the caller may not
    configure, writes nothing. An admin's tool is shared with the workspace; anyone else's starts private."""
    if not principal_can_author_agent_resources(current_user):
        raise _permission_denied(_TOOL_AUTHOR_MESSAGE)
    if not is_tool_exposed_in_catalog(request.name):
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.TOOL_NAME_TAKEN, f"Tool name '{request.name}' is reserved.")
    runtime_fields = await asyncio.to_thread(resolve_sandbox_runtime, **_sandbox_runtime_arguments(request))
    _require_integration_dependencies_unchanged(current_user, runtime_fields["integration_dependencies"], stored=[])
    permissions = _permission_review(request, runtime_fields, current_user)
    if not permissions.approval_required and not principal_can_administer_agent_resources(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_APPROVAL_WAIVER_FORBIDDEN, _APPROVAL_WAIVER_MESSAGE)
    if (
        request.permission_review_fingerprint is not None
        and request.permission_review_fingerprint != permissions.fingerprint
    ):
        raise ApiError(
            409, ErrorCode.TOOL_PERMISSION_REVIEW_STALE, "The tool changed after review. Review its permissions again."
        )
    create_kwargs: dict[str, Any] = {
        "user_id": current_user.user_id,
        "is_public": principal_can_administer_agent_resources(current_user),
        "name": request.name,
        "description": request.description,
        "function_code": request.function_code,
        "parameters": request.parameters,
        "tags": request.tags,
        "group": request.group,
        "icon": request.icon,
        "icon_color": request.icon_color,
        "icon_variant": request.icon_variant,
        "animation_type": request.animation_type,
        "timeline_source": request.timeline_source,
        "show_in_timeline": request.show_in_timeline,
        "show_in_panel": request.show_in_panel,
        "secure_execution": True,
        "execution_timeout": request.execution_timeout,
        "llm_usage": request.llm_usage,
        "client_dependencies": request.client_dependencies,
        "require_approval": permissions.approval_required,
        "evictable": request.evictable,
        "auth": request.auth,
        **runtime_fields,
    }
    db = await get_database()
    try:
        async with write_scope(db, None) as session:
            draft = None
            if draft_id is not None:
                if draft_content is None:
                    raise ValueError("A draft finalization requires its persisted content")
                draft = await lock_catalog_draft(session, draft_id, "tool", draft_content)
                if draft.state.get("created"):
                    # A concurrent retry finalized it while this one waited on the draft lock; read it after
                    # the session closes (QRY-2).
                    raise CatalogDraftAlreadyFinalized(draft.state["tool_id"])
            await require_configurable_agents(session, current_user, request.agent_ids)
            existing = await ToolService.get_tool_by_name(request.name, session=session, include_archived=True)
            # An archived custom tool's name is reused only by its creator or an admin.
            if existing is not None and (
                existing.archived_at is None
                or not _is_editable_kind(existing)
                or not principal_can_change_owned_resource(current_user, existing.created_by_user_id)
            ):
                raise ApiError(
                    status.HTTP_409_CONFLICT,
                    ErrorCode.TOOL_NAME_TAKEN,
                    f"A tool named '{request.name}' already exists.",
                )
            if existing is not None:
                created = await ToolService.replace_archived_user_tool(existing.id, session=session, **create_kwargs)
            else:
                created = await ToolService.create_tool(session=session, **create_kwargs)
            await AgentCatalogStore(db).assign_tool_to_agents(request.agent_ids, created.id, session=session)
            if draft is not None:
                await mark_catalog_draft_created(session, draft, "tool", created.id, assigned=bool(request.agent_ids))
            await record_catalog_mutation(
                session,
                current_user,
                action="tool.create",
                kind="tool",
                resource_id=created.id,
                before=None,
                after={**request.model_dump(mode="json"), "revision": int(created.metadata.get("version") or 1)},
                origin_draft=draft,
            )
    except AgentsNotFoundError as exc:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.AGENT_NOT_FOUND,
            f"Agents not found: {', '.join(exc.agent_ids)}.",
            {"agent_ids": list(exc.agent_ids)},
        ) from exc
    except AgentNotConfigurable as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_CONFIGURATION_FORBIDDEN, str(exc)) from exc
    except CustomApiReferenceError as exc:
        raise _tool_invalid(str(exc), field="integration_dependencies") from exc
    except ToolRevisionConflict as exc:
        raise ApiError(
            409,
            ErrorCode.TOOL_REGISTRATION_CONFLICT,
            "The tool registration changed; reload the catalog and retry.",
        ) from exc
    except ConstraintViolation as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION or constraint_name(exc) not in {
            "uq_tools_name",
            "idx_tools_name_unique",
        }:
            raise
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_NAME_TAKEN,
            f"A tool named '{request.name}' already exists.",
        ) from exc
    except CatalogDraftAlreadyFinalized as finalized:
        return await _tool_detail(await _require_tool(UUID(finalized.resource_id)), current_user)
    await invalidate_tenant_runtime_caches(tools=True, operation="tool creation")
    return await _tool_detail(await _require_tool(UUID(created.id)), current_user)


@router.patch(
    "/tools/{tool_id}",
    summary="Update a tool",
    response_model=ToolDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
    # Each kind of change checks its own permission (and a machine token's scope) in the handler.
    dependencies=[authorize(AGENT_AUTHOR, detail=_TOOL_AUTHOR_MESSAGE)],
)
async def update_tool(request: ToolUpdateRequest, tool_id: ToolIdPath, current_user: CurrentUser) -> ToolDetail:
    """Atomically update workspace availability and sharing, approval and argument settings (tenant admins), and an
    authored custom definition (its creator or a tenant admin)."""
    return await _update_tool(request, tool_id, current_user)


async def _require_settings_write(request: ToolUpdateRequest, current_user: AuthenticatedPrincipal) -> None:
    """Workspace availability, sharing and argument settings need a tool admin; approval needs an approval admin, and
    a member asking to turn it off is told only an admin waives it."""
    if request.available is not None or request.is_public is not None or request.changes_argument_settings:
        await _require_tool_write(current_user)
    if request.changes_approval:
        if request.approval_required is False and not principal_can_administer_agent_resources(current_user):
            raise ApiError(
                status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_APPROVAL_WAIVER_FORBIDDEN, _APPROVAL_WAIVER_MESSAGE
            )
        await _require_tool_approval_write(current_user)


def _require_definition_change(
    current_user: AuthenticatedPrincipal,
    tool: ToolData,
    configuration_patch: Mapping[str, Any],
    function_code: Any,
    *,
    restores_version: bool,
) -> None:
    """The caller may change the locked tool's definition. Only a tenant admin changes its integrations, or the code
    or restored version that runs with them once it has any."""
    _require_tool_change(current_user, tool)
    stored = tool.configuration.get("integration_dependencies") or []
    if "integration_dependencies" in configuration_patch:
        _require_integration_dependencies_unchanged(
            current_user, configuration_patch["integration_dependencies"], stored=stored
        )
    changes_code = restores_version or (function_code is not _UNSET and function_code != tool.function_code)
    if stored and changes_code and not principal_can_administer_agent_resources(current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_INTEGRATIONS_FORBIDDEN, _INTEGRATION_CODE_MESSAGE)


async def _update_tool(
    request: ToolUpdateRequest,
    tool_id: UUID,
    current_user: AuthenticatedPrincipal,
    *,
    restored_from_revision: int | None = None,
    restored_definition: ToolDefinitionDocument | None = None,
) -> ToolDetail:
    """Atomically update a tool's workspace availability and sharing, approval default, fixed and system-value
    arguments, and (custom tools) definition."""
    await _require_settings_write(request, current_user)
    await _sync_system_tools()
    tool = await _require_visible_tool(tool_id, current_user)
    if request.changes_definition:
        _require_tool_change(current_user, tool)
    if request.changes_definition and not _is_editable_kind(tool):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_NOT_EDITABLE,
            f"Tool '{tool.name}' is a {tool.source} tool; only its availability and approval can change.",
        )
    current_revision = int((tool.metadata or {}).get("version") or 1)
    if request.expected_revision is not None and request.expected_revision != current_revision:
        raise _revision_conflict(current_revision)
    definition_tool = tool
    restoring = restored_definition is not None
    if restored_definition is not None:
        definition_tool = replace(
            tool,
            configuration={
                **{
                    key: value
                    for key, value in tool.configuration.items()
                    if key not in TOOL_CONFIGURATION_DEFINITION_FIELDS
                },
                **restored_definition.configuration,
            },
        )
    description, function_code, configuration_patch = (
        await asyncio.to_thread(_definition_patch, definition_tool, request)
        if request.changes_definition
        else (None, None, {})
    )
    db = await get_database()
    # Boundary: runtime caches are invalidated after this function's own commit.
    async with write_scope(db, None) as session:
        try:
            await acquire_locks(session, [tool_lock_key(tool.name)])
            locked = await ToolService.get_tool(tool.id, session=session, for_update=True)
            if locked is None or locked.archived_at is not None:
                raise _tool_not_found(tool_id)
            locked_revision = int(locked.metadata.get("version") or 1)
            if (
                locked_revision != current_revision
                or locked.name != tool.name
                or locked.source != tool.source
                or locked.metadata.get("created_via") != tool.metadata.get("created_via")
            ):
                raise _revision_conflict(locked_revision)
            tool = locked
            if request.changes_definition:
                _require_definition_change(
                    current_user, tool, configuration_patch, function_code, restores_version=restoring
                )
                updated = await ToolService.update_tool(
                    tool.id,
                    description=description,
                    function_code=function_code,
                    configuration_patch=configuration_patch,
                    expected_version=current_revision,
                    session=session,
                    actor_user_id=current_user.user_id,
                    replace_definition=restoring,
                )
                if updated is None:
                    raise _tool_not_found(tool_id)
                if not request.changes_argument_settings:
                    validate_stored_argument_settings(updated)
            if request.changes_approval:
                if request.approval_required is None:
                    raise RuntimeError("ToolUpdateRequest admitted approval_timeout without approval_required")
                if (
                    await ToolService.set_tool_approval_config(
                        tool.id,
                        require_approval=request.approval_required,
                        approval_timeout=request.approval_timeout,
                        session=session,
                    )
                    is None
                ):
                    raise _tool_not_found(tool_id)
            if request.changes_argument_settings and (
                await ToolService.set_tool_argument_settings(
                    tool.id,
                    locked_arguments=request.locked_arguments,
                    bound_arguments=request.bound_arguments,
                    session=session,
                )
                is None
            ):
                raise _tool_not_found(tool_id)
            if (
                request.available is not None
                and await ToolService.set_tool_available(tool.id, request.available, session=session) is None
            ):
                raise _tool_not_found(tool_id)
            if (
                request.is_public is not None
                and await ToolService.set_tool_public(tool.id, request.is_public, session=session) is None
            ):
                raise _tool_not_found(tool_id)
            final_tool = await ToolService.get_tool(tool.id, session=session)
            if final_tool is None:
                raise _tool_not_found(tool_id)
        except RequiredToolError as exc:
            raise _tool_required(exc) from exc
        except ToolInUseByOtherAgents as exc:
            raise ApiError(
                status.HTTP_409_CONFLICT,
                ErrorCode.TOOL_IN_USE_BY_OTHER_AGENTS,
                str(exc),
                {"agents": [{"id": agent_id, "name": name} for agent_id, name in exc.agents]},
            ) from exc
        except ToolRevisionConflict as exc:
            latest = await ToolService.get_tool(tool.id, session=session)
            raise _revision_conflict(
                int(latest.metadata.get("version") or 1) if latest is not None else current_revision
            ) from exc
        except CustomApiReferenceError as exc:
            raise _tool_invalid(str(exc), field="integration_dependencies") from exc
        except ValueError as exc:
            raise _tool_invalid(str(exc)) from exc
        await record_catalog_mutation(
            session,
            current_user,
            action="tool.restore" if restored_from_revision is not None else "tool.update",
            kind="tool",
            resource_id=tool.id,
            restored_from_revision=restored_from_revision,
            before={
                "name": tool.name,
                "description": tool.description,
                "configuration": tool.configuration,
                "function_code": tool.function_code,
                "available": tool.available,
                "is_public": tool.is_public,
                "revision": current_revision,
            },
            after={
                "name": final_tool.name,
                "description": final_tool.description,
                "configuration": final_tool.configuration,
                "function_code": final_tool.function_code,
                "available": final_tool.available,
                "is_public": final_tool.is_public,
                "revision": int(final_tool.metadata.get("version") or 1),
            },
        )
    await invalidate_tenant_runtime_caches(tools=True, operation="tool update")
    return await _tool_detail(await _require_visible_tool(tool_id, current_user), current_user)


def _revision_conflict(current_revision: int) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.TOOL_REVISION_CONFLICT,
        "The tool changed since it was read; reload it and retry.",
        {"current_revision": current_revision},
    )


@router.delete(
    "/tools/{tool_id}",
    summary="Delete a custom tool",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
    dependencies=[TOOL_WRITE_GATE],
)
async def delete_tool(tool_id: ToolIdPath, current_user: CurrentUser) -> Response:
    """A custom tool's creator or a tenant admin deletes it once it is unassigned."""
    tool = await _require_visible_tool(tool_id, current_user)
    _require_tool_change(current_user, tool)
    if not _is_editable_kind(tool):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_NOT_DELETABLE,
            f"Tool '{tool.name}' is a {tool.source} tool and is removed by its owner, not deleted here.",
        )
    db = await get_database()
    async with write_scope(db, None) as session:
        archived = await ToolService.archive_tool(tool.id, session=session)
        if archived:
            await record_catalog_mutation(
                session,
                current_user,
                action="tool.delete",
                kind="tool",
                resource_id=tool.id,
                before={"name": tool.name, "configuration": tool.configuration, "function_code": tool.function_code},
                after=None,
            )
    if not archived:
        # The count is for the message only, so it is read after the refused archive's session closes (QRY-2).
        assigned = await ToolService.count_active_assignments(tool.id)
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_ASSIGNED,
            f"Tool '{tool.name}' is assigned to {assigned} agent(s); unassign it from every agent before deleting.",
            {"agent_count": assigned},
        )
    await invalidate_tenant_runtime_caches(tools=True, operation="tool deletion")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/tools/{tool_id}/stats",
    summary="Get a tool's approval statistics",
    response_model=ToolApprovalStats,
    responses=api_error_responses(403, 404, 503),
)
async def get_tool_approval_stats(tool_id: ToolIdPath, current_user: CurrentUser) -> ToolApprovalStats:
    await _require_tool_admin(current_user)
    tool = await _require_tool(tool_id)
    try:
        stats = await get_approval_manager().get_approval_statistics(tool.id)
    except ApprovalStatisticsUnavailable as exc:
        logger.warning("Tool approval statistics unavailable", event="tools.approval_stats_unavailable", exc_info=True)
        raise ApiError(
            503,
            ErrorCode.APPROVAL_STATISTICS_UNAVAILABLE,
            "Approval statistics for this tool are temporarily unavailable. Try again shortly.",
        ) from exc
    if stats is None:
        # No run of the tool has reached the approval step.
        stats = ApprovalStats(tool_id=tool.id, tool_name=tool.name)
    return ToolApprovalStats(
        tool_id=tool.id,
        total_requests=stats.total_requests,
        approved_count=stats.approved_count,
        denied_count=stats.denied_count,
        timeout_count=stats.timeout_count,
        cancelled_count=stats.cancelled_count,
        orphaned_count=stats.orphaned_count,
        success_rate=stats.success_rate,
        avg_response_time=stats.avg_response_time,
    )


# =============================================================================
# AGENT ASSIGNMENT
# =============================================================================


async def _authorize_assignment_read(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    if include_unavailable:
        await _require_tool_admin(current_user)


async def _agent_tool_summaries(
    agent: AgentRef,
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool,
    session: DbSession | None = None,
    tool_id: str | None = None,
) -> list[AgentToolSummary]:
    """The agent's active assignments (one tool when ``tool_id`` is given), each with its overrides."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        configs = await agent_tool_assignment_configs(scoped, agent.id, tool_id)
        summaries = (
            await _load_summaries(
                current_user, include_unavailable=include_unavailable, tool_ids=list(configs), session=scoped
            )
            if configs
            else []
        )
    return [
        AgentToolSummary(**summary.model_dump(), assignment=_assignment(summary.name, configs[summary.id]))
        for summary in summaries
    ]


def _assignment(tool_name: str, config: Any) -> ToolAssignment:
    if not isinstance(config, dict):
        raise RuntimeError(f"agent_tools.config for tool '{tool_name}' must be a JSON object")
    require_approval = config.get("require_approval")
    if require_approval is not None and not isinstance(require_approval, bool):
        raise RuntimeError(f"agent_tools.config.require_approval for tool '{tool_name}' must be a boolean")
    execution_timeout = config.get("execution_timeout")
    if execution_timeout is not None and (
        isinstance(execution_timeout, bool) or not isinstance(execution_timeout, int | float) or execution_timeout <= 0
    ):
        raise RuntimeError(f"agent_tools.config.execution_timeout for tool '{tool_name}' must be a positive number")
    return ToolAssignment(
        approval_required=require_approval,
        approval_timeout=validate_approval_timeout_seconds(
            config.get("approval_timeout"), field_name=f"agent_tools.config.approval_timeout for tool '{tool_name}'"
        ),
        execution_timeout=None if execution_timeout is None else float(execution_timeout),
        automatically_attached=config.get("_managed_by_tool_requirement") is True,
        required_by=list(config.get("_required_by") or []),
    )


async def _list_agent_tools(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
) -> list[AgentToolSummary]:
    return await _agent_tool_summaries(agent, current_user, include_unavailable=include_unavailable, session=session)


def _assignment_overrides(body: ToolAssignmentConfig) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if body.approval_required is not None:
        overrides["require_approval"] = body.approval_required
    if body.approval_timeout is not None:
        overrides["approval_timeout"] = body.approval_timeout
    if body.execution_timeout is not None:
        overrides["execution_timeout"] = body.execution_timeout
    return overrides


async def _assign_tool(
    agent: AgentRef, tool_id: UUID, current_user: AuthenticatedPrincipal, body: ToolAssignmentConfig | None
) -> AgentToolSummary:
    tool = await _require_visible_tool(tool_id, current_user)
    if not tool.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.TOOL_UNAVAILABLE,
            f"Tool '{tool.name}' is unavailable and cannot be assigned to an agent.",
        )
    db = await get_database()
    try:
        async with write_scope(db, None) as session:
            # The row lock orders this assignment with a concurrent un-share, which locks the same row first.
            locked = await ToolService.get_tool(tool.id, session=session, for_update=True)
            if locked is None or locked.archived_at is not None or not _tool_is_visible(current_user, locked):
                raise _tool_not_found(tool_id)
            if not locked.available:
                raise ApiError(
                    status.HTTP_409_CONFLICT,
                    ErrorCode.TOOL_UNAVAILABLE,
                    f"Tool '{tool.name}' is unavailable and cannot be assigned to an agent.",
                )
            overrides = None if body is None else _assignment_overrides(body)
            if overrides is not None:
                await require_approval_overrides_within_policy(
                    session, current_user, {tool.id: overrides.get("require_approval")}
                )
            await AgentCatalogStore(db).assign_tool_to_agent(agent.id, tool.id, overrides, session=session)
            await record_catalog_mutation(
                session,
                current_user,
                action="tool.assign",
                kind="tool",
                resource_id=tool.id,
                before=None,
                after={"name": tool.name, "agent_ids": [agent.id], "overrides": overrides},
            )
    except ApprovalWaiverDenied as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.TOOL_APPROVAL_WAIVER_FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.TOOL_ASSIGNMENT_CONFLICT, str(exc)) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="tool assignment")
    (summary,) = await _agent_tool_summaries(agent, current_user, include_unavailable=True, tool_id=tool.id)
    return summary


async def _unassign_tool(agent: AgentRef, tool_id: UUID, current_user: AuthenticatedPrincipal) -> None:
    # Removing a tool from an agent the caller may change needs no view of the tool: it may be private to its creator.
    tool = await _require_tool(tool_id)
    db = await get_database()
    try:
        async with write_scope(db, None) as session:
            await AgentCatalogStore(db).unassign_tool_from_agent(agent.id, tool.id, session=session)
            await record_catalog_mutation(
                session,
                current_user,
                action="tool.unassign",
                kind="tool",
                resource_id=tool.id,
                before={"name": tool.name, "agent_ids": [agent.id]},
                after=None,
            )
    except RequiredToolError as exc:
        raise _tool_required(exc) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="tool unassignment")


TOOL_ASSIGNMENTS = AgentAssignmentSpec(
    segment="tools",
    id_param="tool_id",
    id_type=UUID,
    response_model=AgentToolSummary,
    authorize_read=_authorize_assignment_read,
    write_policy=TOOL_WRITE_GATE,
    list_assigned=_list_agent_tools,
    assign=_assign_tool,
    unassign=_unassign_tool,
    assign_body=ToolAssignmentConfig,
)
router.include_router(agent_assignment_router(TOOL_ASSIGNMENTS))
