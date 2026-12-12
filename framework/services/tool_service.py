"""
Tool service for managing persistent user-created tools.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any, Literal, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_current_tenant, get_database
from framework.integrations.custom_api_references import validate_custom_api_references
from framework.integrations.tool_dependencies import parse_tool_integration_dependencies
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig, validate_approval_timeout_seconds
from framework.services.agent_tool_requirements import RequiredToolError, get_agent_tool_requirements
from framework.services.execution_locks import acquire_locks, tool_lock_key
from framework.tools.argument_locks import (
    BOUND_ARGUMENTS_KEY,
    LOCKED_ARGUMENTS_KEY,
    configured_locked_arguments,
    require_enabled_model_locks,
    validate_bound_arguments,
    validate_locked_arguments,
)
from framework.tools.auth import validate_tool_execution_policy
from framework.tools.catalog import (
    CUSTOM_TOOL_SOURCE,
    MCP_SERVER_TOOL_SOURCE,
    SYSTEM_TOOL_SOURCE,
    TOOLKIT_TOOL_SOURCE,
    ToolSource,
    validate_tool_source,
)
from framework.tools.history import TOOL_CONFIGURATION_DEFINITION_FIELDS, archive_tool_definition
from framework.tools.integration_dependencies import (
    integration_dependencies_to_dicts,
    normalize_tool_integration_dependencies,
)
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject

logger = get_logger()

_LIST_TOOLS_SQL = (
    "SELECT * FROM tools WHERE available = true AND archived_at IS NULL ORDER BY created_at DESC, id DESC LIMIT :limit"
)
_LIST_NON_SYSTEM_TOOLS_SQL = (
    "SELECT * FROM tools WHERE available = true AND archived_at IS NULL AND source <> 'system' "
    "ORDER BY created_at DESC, id DESC LIMIT :limit"
)

# Sentinel for `update_tool` field arguments so callers can distinguish
# "field not provided" (skip the SQL SET clause) from "field explicitly
# set to None" (write `NULL` to the column to clear it). `None` alone
# can't carry that distinction.
_UNSET: Any = object()
_MCP_TOOL_CONFIGURATION_KEYS: frozenset[str] = frozenset(
    {
        "animation_type",
        "auth",
        BOUND_ARGUMENTS_KEY,
        "display_name",
        "evictable",
        "execution_timeout",
        "group",
        "icon",
        "icon_color",
        "icon_variant",
        "integration_dependencies",
        LOCKED_ARGUMENTS_KEY,
        "mcp",
        "approval_timeout",
        "require_approval",
        "show_in_panel",
        "show_in_timeline",
        "timeline_source",
        "supports_async",
        "runtime_visibility",
        "tags",
    }
)
_CUSTOM_API_TOOL_CONFIGURATION_KEYS: frozenset[str] = frozenset(
    {
        "approval_timeout",
        "auth",
        BOUND_ARGUMENTS_KEY,
        "custom_api",
        "execution_timeout",
        LOCKED_ARGUMENTS_KEY,
        "require_approval",
        "supports_async",
    }
)


class ToolRevisionConflict(RuntimeError):
    """The stored tool changed after the caller read it."""


class UnsupportedPythonToolError(ValueError):
    """Raised when a tool row holds Python ``function_code``, which no runtime executes.

    Migration ``0337_archive_python_function_code_tools`` archives every saved Python row, so loading one is a bug.
    """

    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        super().__init__(
            f"Tool {tool_name!r} is a saved Python function-code tool. Python function-code tools are no longer "
            "supported; recreate it as a JavaScript tool with sandbox_mode='sugarbun'."
        )


def _is_python_function_code_row(function_code: Any, configuration: dict[str, Any]) -> bool:
    return (
        isinstance(function_code, str)
        and bool(function_code.strip())
        and configuration.get("sandbox_mode") != "sugarbun"
    )


def _approval_timeout_from_config(config: dict[str, Any]) -> int | None:
    return validate_approval_timeout_seconds(
        config.get("approval_timeout"),
        field_name="configuration.approval_timeout",
    )


def _normalize_integration_dependencies_config(value: Any, *, owner_label: str) -> list[dict[str, Any]]:
    try:
        normalized = normalize_tool_integration_dependencies([] if value is None else value, owner_label=owner_label)
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    return integration_dependencies_to_dicts(normalized, include_runtime_only=True)


def _persist_integration_dependencies(
    value: list[dict[str, Any]] | None,
    *,
    owner_label: str,
) -> list[dict[str, Any]]:
    if not value:
        return []
    first = value[0]
    if isinstance(first, dict) and "integration_id" in first:
        return list(value)
    return _normalize_integration_dependencies_config(value, owner_label=owner_label)


@dataclass
class ToolData:
    """Persistence row for a tool. Agent assignments live in ``agent_tools``."""

    id: str
    name: str
    description: str | None
    function_code: str | None
    configuration: dict[str, Any] = field(default_factory=dict)
    created_by_user_id: str | None = None  # Auth0 user ID
    source: ToolSource = CUSTOM_TOOL_SOURCE
    created_at: datetime | None = None
    updated_at: datetime | None = None
    available: bool = True
    # Shared with the workspace; a private tool is seen and assigned only by its creator and tenant admins.
    is_public: bool = field(kw_only=True)
    archived_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.source = validate_tool_source(self.source)
        # Stored rows may carry `icon_type`; it is discarded.
        if "icon_type" in self.configuration:
            self.configuration = {key: value for key, value in self.configuration.items() if key != "icon_type"}
        if self.created_at is None:
            self.created_at = utc_now_aware()
        if self.updated_at is None:
            self.updated_at = utc_now_aware()

    @property
    def runtime_available(self) -> bool:
        if self.source != MCP_SERVER_TOOL_SOURCE:
            return True
        from framework.mcp.models import parse_mcp_tool_configuration  # noqa: PLC0415  # LAYER-1: cycle with mcp.models

        return parse_mcp_tool_configuration(self.configuration).catalog_status == "active"


@dataclass(frozen=True)
class ToolCatalogRow:
    """Read-only settings metadata, deliberately lacking executable code and credentials."""

    id: str
    name: str
    description: str | None
    source: ToolSource
    created_by_user_id: str | None
    available: bool
    is_public: bool
    created_at: datetime
    updated_at: datetime
    revision: int
    configuration: dict[str, Any]
    default_requires_approval: bool
    is_custom_api: bool
    runtime_issue: Literal["tool_unloadable"] | None = None


def tool_runtime_from_data(tool_data: "ToolData"):
    """Build a runtime Tool from a persisted ToolData row.

    Single source of truth for translating persistence -> runtime so the
    /tools API and tenant lazy-load both produce identical Tool instances,
    including version/updated_at metadata used by tool info responses.
    """
    from framework.tools.tool import Tool  # noqa: PLC0415  # LAYER-1: cycle, framework.tools.tool imports this module

    config = tool_data.configuration or {}
    if tool_data.source == CUSTOM_TOOL_SOURCE and "custom_api" in config:
        from framework.integrations.custom_api_models import (  # noqa: PLC0415  # LAYER-1: cycle, framework.integrations.custom_api_models imports this module at load time
            parse_custom_api_tool_configuration,
        )
        from framework.integrations.custom_api_runtime import (  # noqa: PLC0415  # LAYER-1: cycle, framework.integrations.custom_api_runtime imports this module at load time
            CustomApiTool,
        )

        custom_config = parse_custom_api_tool_configuration(config)
        require_approval = config.get("require_approval", True)
        if not isinstance(require_approval, bool):
            raise ValueError("configuration.require_approval must be a boolean")
        execution_timeout = config.get("execution_timeout", 30.0)
        tool = CustomApiTool(
            name=tool_data.name,
            description=tool_data.description,
            api_config=custom_config,
            require_approval=require_approval,
            approval_timeout=_approval_timeout_from_config(config),
            execution_timeout=execution_timeout,
        )
        tool._id = tool_data.id
        tool.version = int((tool_data.metadata or {}).get("version") or 1)
        tool.updated_at = tool_data.updated_at
        tool.persistent_metadata = dict(tool_data.metadata or {})
        tool.runtime_configuration = dict(config)
        return tool
    if tool_data.source == MCP_SERVER_TOOL_SOURCE:
        from framework.mcp.models import parse_mcp_tool_configuration  # noqa: PLC0415  # LAYER-1: cycle with mcp.models
        from framework.mcp.runtime_tool import McpTool  # noqa: PLC0415  # LAYER-1: import cycle with mcp.runtime_tool

        mcp_config = parse_mcp_tool_configuration(config)
        require_approval = config.get("require_approval", True)
        if not isinstance(require_approval, bool):
            raise ValueError("configuration.require_approval must be a boolean")
        approval_timeout = _approval_timeout_from_config(config)
        execution_timeout = config.get("execution_timeout")
        mcp_tool = McpTool(
            name=tool_data.name,
            description=tool_data.description,
            mcp_config=mcp_config,
            label=config.get("display_name"),
            require_approval=require_approval,
            approval_timeout=approval_timeout,
            tags=config.get("tags", []),
            group=config.get("group", "MCP"),
            icon=config.get("icon"),
            icon_color=config.get("icon_color"),
            icon_variant=config.get("icon_variant"),
            animation_type=config.get("animation_type"),
            timeline_source=config.get("timeline_source"),
            show_in_timeline=config.get("show_in_timeline", True),
            show_in_panel=config.get("show_in_panel", False),
            evictable=config.get("evictable", False),
            auth=config.get("auth"),
            supports_async=config.get("supports_async", False),
            runtime_visibility=config.get("runtime_visibility", "always"),
            execution_timeout=30.0 if execution_timeout is None else execution_timeout,
        )
        mcp_tool._id = tool_data.id
        mcp_tool.version = int((tool_data.metadata or {}).get("version") or 1)
        mcp_tool.updated_at = tool_data.updated_at
        mcp_tool.persistent_metadata = dict(tool_data.metadata or {})
        return mcp_tool

    if _is_python_function_code_row(tool_data.function_code, config):
        raise UnsupportedPythonToolError(tool_data.name)

    require_approval = config.get("require_approval", False)
    if not isinstance(require_approval, bool):
        raise ValueError("configuration.require_approval must be a boolean")
    approval_cfg = (
        ApprovalConfig(
            enabled=True,
            timeout_seconds=_approval_timeout_from_config(config),
        )
        if require_approval
        else None
    )
    # Conditionally include `execution_timeout` only when the persisted config
    # carries a non-None value. Passing `execution_timeout=None` overrides
    # `Tool.__init__`'s 10.0 default, then `float(self.execution_timeout)` in
    # `_execute_with_retry` crashes with TypeError on every call.
    tool_kwargs: dict[str, Any] = {
        "name": tool_data.name,
        "description": tool_data.description,
        "function_code": tool_data.function_code,
        # The persisted ``display_name`` is the decorator-time label
        # (no tenant override applies to tools); pass it as ``label`` so
        # the rehydrated Tool's ``self.label`` matches what the @tool
        # decorator set at definition time.
        "label": config.get("display_name"),
        "tags": config.get("tags", []),
        "group": config.get("group"),
        "icon": config.get("icon"),
        "icon_color": config.get("icon_color"),
        "icon_variant": config.get("icon_variant"),
        "animation_type": config.get("animation_type"),
        "timeline_source": config.get("timeline_source"),
        "source": tool_data.source,
        "show_in_timeline": config.get("show_in_timeline", True),
        "show_in_panel": config.get("show_in_panel", False),
        "secure_execution": config.get("secure_execution", True),
        "sandbox_mode": config.get("sandbox_mode", "auto"),
        "evictable": config.get("evictable", False),
        "auth": config.get("auth"),
        "supports_async": config.get("supports_async", False),
        "runtime_visibility": config.get("runtime_visibility", "always"),
        "llm_usage": config.get("llm_usage"),
        "client_dependencies": config.get("client_dependencies", []),
        "integration_dependencies": config.get("integration_dependencies", []),
        "approval_config": approval_cfg,
        "args_schema": config.get("args_schema"),
        "param_descriptions": config.get("param_descriptions"),
    }
    timeout_override = config.get("execution_timeout")
    if timeout_override is not None:
        tool_kwargs["execution_timeout"] = timeout_override
    raw_integration_deps = list(config.get("integration_dependencies") or [])
    uses_toolkit_deps = (
        bool(raw_integration_deps)
        and isinstance(raw_integration_deps[0], dict)
        and "integration_id" in raw_integration_deps[0]
    )
    if uses_toolkit_deps:
        tool_kwargs["integration_dependencies"] = []
    tool = Tool(**tool_kwargs)
    tool._id = tool_data.id
    tool.version = int((tool_data.metadata or {}).get("version") or 1)
    tool.updated_at = tool_data.updated_at
    tool.persistent_metadata = dict(tool_data.metadata or {})
    tool.runtime_configuration = dict(tool_data.configuration or {})
    if uses_toolkit_deps:
        tool.toolkit_integration_dependencies = parse_tool_integration_dependencies(
            tool_data.name, raw_integration_deps
        )
    return tool


def validate_stored_argument_settings(tool_data: "ToolData") -> None:
    """Refuse a tool definition whose stored fixed or system-value arguments no longer fit its arguments.

    A definition change (a custom API operation replace, a toolkit re-import, a custom tool edit) keeps the tool
    row's argument settings; one that names a removed argument or one whose new type refuses it would otherwise
    take the tool away from every agent when it next loads.

    Raises:
        ValueError: A setting does not validate against the tool's new arguments.
    """
    configuration = tool_data.configuration
    if LOCKED_ARGUMENTS_KEY not in configuration and BOUND_ARGUMENTS_KEY not in configuration:
        return
    try:
        configured_locked_arguments(tool_runtime_from_data(tool_data), configuration)
    except ValueError as exc:
        raise ValueError(
            f"Tool '{tool_data.name}' keeps its fixed and system-value arguments across definition changes, and "
            f"they do not fit the new definition: {exc}. Change those settings first."
        ) from exc


def _validate_tool_runtime_contract(
    *,
    name: str,
    description: str | None,
    function_code: Any,
    configuration: dict[str, Any],
    source: ToolSource = CUSTOM_TOOL_SOURCE,
) -> None:
    from framework.tools.tool import Tool  # noqa: PLC0415  # LAYER-1: cycle, framework.tools.tool imports this module

    source = validate_tool_source(source)
    if source == CUSTOM_TOOL_SOURCE and "custom_api" in configuration:
        from framework.integrations.custom_api_models import (  # noqa: PLC0415  # LAYER-1: cycle, framework.integrations.custom_api_models imports this module at load time
            parse_custom_api_tool_configuration,
        )

        if function_code is not None:
            raise ValueError("Custom API tools must persist function_code=NULL")
        extras = sorted(set(configuration) - _CUSTOM_API_TOOL_CONFIGURATION_KEYS)
        if extras:
            raise ValueError(f"Unsupported custom API tool configuration keys: {extras}")
        if configuration.get("auth") != "service":
            raise ValueError("Custom API tools require auth='service'")
        if configuration.get("supports_async") is not False:
            raise ValueError("Custom API tools do not support asynchronous dispatch")
        execution_timeout = configuration.get("execution_timeout")
        if (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("Custom API tool execution_timeout must be a positive number")
        _approval_timeout_from_config(configuration)
        parse_custom_api_tool_configuration(configuration)
        return
    if source == MCP_SERVER_TOOL_SOURCE:
        from framework.mcp.models import parse_mcp_tool_configuration  # noqa: PLC0415  # LAYER-1: cycle with mcp.models

        if function_code is not None:
            raise ValueError("MCP tools must persist function_code=NULL")
        extras = sorted(set(configuration) - _MCP_TOOL_CONFIGURATION_KEYS)
        if extras:
            raise ValueError(f"Unsupported MCP tool configuration keys: {extras}")
        execution_timeout = configuration.get("execution_timeout")
        if execution_timeout is not None and (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("MCP tool configuration.execution_timeout must be a positive number")
        _approval_timeout_from_config(configuration)
        parse_mcp_tool_configuration(configuration)
        return
    if source == TOOLKIT_TOOL_SOURCE and (function_code or "") == "":
        if not configuration.get("export_name"):
            raise ValueError("customer_toolkit tools require configuration.export_name")
        if configuration.get("sandbox_mode") != "sugarbun":
            raise ValueError("customer_toolkit tools require sandbox_mode='sugarbun'")
        return
    if _is_python_function_code_row(function_code, configuration):
        raise UnsupportedPythonToolError(name)
    if configuration.get("sandbox_mode") == "sugarbun" and (function_code or "").strip():
        if not configuration.get("export_name"):
            raise ValueError("JavaScript tools require configuration.export_name")
        execution_timeout = configuration.get("execution_timeout")
        schema = configuration.get("args_schema") or {"type": "object", "properties": {}}
        Tool(
            name=name,
            description=description or "",
            function_code=function_code,
            args_schema=schema,
            param_descriptions=configuration.get("param_descriptions"),
            secure_execution=configuration.get("secure_execution", True),
            sandbox_mode="sugarbun",
            execution_timeout=10.0 if execution_timeout is None else execution_timeout,
            auth=configuration.get("auth"),
            supports_async=configuration.get("supports_async", False),
        )
        return
    if function_code is None:
        raise ValueError("Only remote-backed tools may persist function_code=NULL")
    raise ValueError("Tools with function_code require JavaScript source and sandbox_mode='sugarbun'")


_REPLACE_ARCHIVED_TOOL_SQL = """
                    UPDATE tools
                    SET
                        created_by_user_id = :user_id,
                        description = :description,
                        function_code = :function_code,
                        configuration = CAST(:configuration AS jsonb),
                        source = :source,
                        extra_metadata = CAST(:metadata AS jsonb),
                        available = true,
                        is_public = :is_public,
                        archived_at = NULL,
                        updated_at = :updated_at
                    WHERE id = :tool_id
                      AND source = 'custom'
                      AND archived_at IS NOT NULL
                      AND revision = :expected_version
                      AND updated_at = :expected_updated_at
                    """


async def _replaceable_archived_tool(
    tool_id: str, *, name: str, source: ToolSource, session: AsyncSession | None
) -> "ToolData":
    """The archived authored custom tool row ``tool_id``; anything else cannot be registered again."""
    existing = await ToolService.get_tool(tool_id, session=session)
    if existing is None:
        raise ToolRevisionConflict("The archived tool no longer exists")
    if existing.name != name:
        raise ValueError(f"Tool {tool_id!r} name mismatch: expected {name!r}, found {existing.name!r}")
    if existing.archived_at is None:
        raise ToolRevisionConflict("The tool is no longer archived")
    if (
        source != CUSTOM_TOOL_SOURCE
        or existing.source != CUSTOM_TOOL_SOURCE
        or existing.metadata.get("created_via") == "custom_api_integration"
    ):
        raise PermissionError("Only archived authored custom tools can be registered again here")
    return existing


async def _replace_archived_tool_row(
    write_session: AsyncSession, existing: "ToolData", *, params: dict[str, Any]
) -> None:
    """Revive the archived row in place under the tool-name lock, guarded by its expected revision."""
    await acquire_locks(write_session, [tool_lock_key(existing.name)])
    result = await write_session.execute(sa.text(_REPLACE_ARCHIVED_TOOL_SQL), params)
    if cast(sa.engine.CursorResult[Any], result).rowcount != 1:
        raise ToolRevisionConflict("The archived tool changed before registration completed")
    await archive_tool_definition(write_session, existing, params["user_id"])
    # Explicit re-registration is a new tool capability, even when the retained row ID is reused.
    await write_session.execute(
        sa.text("DELETE FROM sandbox_legacy_credential_grants WHERE tool_id=CAST(:id AS uuid)"),
        {"id": params["tool_id"]},
    )


class ToolInUseByOtherAgents(Exception):
    """A tool cannot be made private while agents its creator did not create have it assigned."""

    def __init__(self, agents: list[tuple[str, str]]) -> None:
        self.agents = agents
        super().__init__(
            "Remove the tool from these agents before making it private: " + ", ".join(name for _, name in agents) + "."
        )


class ToolService:
    """Service for managing tools (database-per-tenant provides isolation)."""

    @staticmethod
    async def create_tool(
        user_id: str,
        name: str,
        *,
        is_public: bool,
        description: str | None,
        function_code: str,
        parameters: JsonObject | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = None,
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        args_schema: JsonObject | None = None,
        param_descriptions: dict[str, str] | None = None,
        secure_execution: bool = True,
        sandbox_mode: str = "sugarbun",
        execution_timeout: float | None = None,
        llm_usage: JsonObject | None = None,
        client_dependencies: list[str] | None = None,
        integration_dependencies: list[JsonObject] | None = None,
        require_approval: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        source: ToolSource = CUSTOM_TOOL_SOURCE,
        metadata: JsonObject | None = None,
        network_allowlist: list[str] | None = None,
        export_name: str | None = None,
        param_names: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> ToolData:
        """Create a new user tool."""
        source = validate_tool_source(source)
        if source == SYSTEM_TOOL_SOURCE:
            raise ValueError("source='system' is reserved for bundled tools")
        if source == MCP_SERVER_TOOL_SOURCE:
            raise ValueError("Use ToolService.create_mcp_tool() to create MCP tools")
        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )

        # Build configuration dictionary
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_color": icon_color,
            "icon_variant": icon_variant,
            "animation_type": animation_type,
            "timeline_source": timeline_source,
            "show_in_timeline": show_in_timeline,
            "show_in_panel": show_in_panel,
            "args_schema": args_schema,
            "param_descriptions": param_descriptions,
            "secure_execution": secure_execution,
            "sandbox_mode": sandbox_mode,
            "execution_timeout": execution_timeout,
            "llm_usage": llm_usage,
            "client_dependencies": client_dependencies or [],
            "integration_dependencies": _persist_integration_dependencies(
                integration_dependencies,
                owner_label=f"Tool {name!r}",
            ),
            "require_approval": require_approval,
            "evictable": evictable,
            "auth": tool_auth,
            "supports_async": supports_async,
            "parameters": parameters or {},
            "network_allowlist": network_allowlist or [],
            "export_name": export_name,
            "param_names": param_names or [],
        }
        _validate_tool_runtime_contract(
            name=name,
            description=description,
            function_code=function_code,
            configuration=configuration,
            source=source,
        )
        await validate_custom_api_references(configuration.get("integration_dependencies", []), session=session)

        metadata_payload = {
            "ui_created": True,
            "created_via": "api",
            "version": 1,
        }
        metadata_payload.update(metadata or {})
        metadata_payload["version"] = int(metadata_payload.get("version") or 1)

        tool_id = str(uuid.uuid4())
        now = utc_now_aware()
        tool_data = ToolData(
            id=tool_id,
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=function_code,
            configuration=configuration,
            source=source,
            created_at=now,
            updated_at=now,
            is_public=is_public,
            metadata=metadata_payload,
        )

        # Save to database
        await ToolService._save_tool(tool_data, session=session)

        logger.info(f"Created persistent tool '{name}' (ID: {tool_id})")
        return tool_data

    @staticmethod
    async def replace_archived_user_tool(
        tool_id: str,
        *,
        user_id: str,
        is_public: bool,
        name: str,
        description: str | None,
        function_code: str,
        parameters: JsonObject | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = None,
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        args_schema: JsonObject | None = None,
        param_descriptions: dict[str, str] | None = None,
        secure_execution: bool = True,
        sandbox_mode: str = "sugarbun",
        execution_timeout: float | None = None,
        llm_usage: JsonObject | None = None,
        client_dependencies: list[str] | None = None,
        require_approval: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        source: ToolSource = CUSTOM_TOOL_SOURCE,
        metadata: JsonObject | None = None,
        integration_dependencies: list[JsonObject] | None = None,
        network_allowlist: list[str] | None = None,
        export_name: str | None = None,
        param_names: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> ToolData:
        """Reuse an archived tool row for a new registration with the same name."""
        source = validate_tool_source(source)
        if source == SYSTEM_TOOL_SOURCE:
            raise ValueError("source='system' is reserved for bundled tools")
        if source == MCP_SERVER_TOOL_SOURCE:
            raise ValueError("Use ToolService.create_mcp_tool() to create MCP tools")

        existing = await _replaceable_archived_tool(tool_id, name=name, source=source, session=session)

        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_color": icon_color,
            "icon_variant": icon_variant,
            "animation_type": animation_type,
            "timeline_source": timeline_source,
            "show_in_timeline": show_in_timeline,
            "show_in_panel": show_in_panel,
            "args_schema": args_schema,
            "param_descriptions": param_descriptions,
            "secure_execution": secure_execution,
            "sandbox_mode": sandbox_mode,
            "execution_timeout": execution_timeout,
            "llm_usage": llm_usage,
            "client_dependencies": client_dependencies or [],
            "require_approval": require_approval,
            "evictable": evictable,
            "auth": tool_auth,
            "supports_async": supports_async,
            "parameters": parameters or {},
            "integration_dependencies": _persist_integration_dependencies(
                integration_dependencies,
                owner_label=f"Tool {name!r}",
            ),
            "network_allowlist": network_allowlist or [],
            "export_name": export_name,
            "param_names": param_names or [],
        }
        _validate_tool_runtime_contract(
            name=name,
            description=description,
            function_code=function_code,
            configuration=configuration,
            source=source,
        )
        await validate_custom_api_references(configuration.get("integration_dependencies", []), session=session)

        current_version = int((existing.metadata or {}).get("version") or 1)
        metadata_payload = dict(metadata or {})
        metadata_payload.update(
            {
                "ui_created": True,
                "created_via": "api",
                "version": current_version + 1,
            }
        )

        now = utc_now_aware()
        params = {
            "tool_id": tool_id,
            "user_id": user_id,
            "is_public": is_public,
            "description": description,
            "function_code": function_code,
            "configuration": json.dumps(configuration),
            "metadata": json.dumps(metadata_payload),
            "updated_at": now,
            "expected_version": current_version,
            "expected_updated_at": existing.updated_at,
        }

        params["source"] = source
        if session is not None:
            await _replace_archived_tool_row(session, existing, params=params)
        else:
            async with write_scope(await get_database(), session) as write_session:
                await _replace_archived_tool_row(write_session, existing, params=params)

        revived = await ToolService.get_tool(tool_id, session=session)
        if revived is None or revived.archived_at is not None:
            raise RuntimeError(f"Failed to replace archived tool {name!r}")
        logger.info(f"Replaced archived tool '{name}' (ID: {tool_id})")
        return revived

    @staticmethod
    def build_mcp_tool(
        *,
        user_id: str,
        name: str,
        description: str | None,
        mcp_config: JsonObject,
        display_name: str | None = None,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug-2",
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = "mcp",
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        execution_timeout: float | None = 30.0,
        require_approval: bool = True,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        metadata: JsonObject | None = None,
        available: bool = False,
    ) -> ToolData:
        """Validate and build an imported MCP definition without database I/O."""
        if not isinstance(available, bool):
            raise ValueError("available must be a boolean")
        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_color": icon_color,
            "icon_variant": icon_variant,
            "animation_type": animation_type,
            "timeline_source": timeline_source,
            "show_in_timeline": show_in_timeline,
            "show_in_panel": show_in_panel,
            "execution_timeout": execution_timeout,
            "require_approval": require_approval,
            "evictable": evictable,
            "auth": tool_auth,
            "supports_async": supports_async,
            "display_name": display_name,
            "mcp": mcp_config,
        }
        _validate_tool_runtime_contract(
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=MCP_SERVER_TOOL_SOURCE,
        )
        metadata_payload = {
            "ui_created": False,
            "created_via": "mcp_import",
            "version": 1,
        }
        metadata_payload.update(metadata or {})
        metadata_payload["version"] = int(metadata_payload.get("version") or 1)

        tool_id = str(uuid.uuid4())
        now = utc_now_aware()
        tool_data = ToolData(
            id=tool_id,
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=MCP_SERVER_TOOL_SOURCE,
            created_at=now,
            updated_at=now,
            available=available,
            is_public=True,
            metadata=metadata_payload,
        )
        return tool_data

    @staticmethod
    async def create_mcp_tool(
        *,
        user_id: str,
        name: str,
        description: str | None,
        mcp_config: JsonObject,
        display_name: str | None = None,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug-2",
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = "mcp",
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        execution_timeout: float | None = 30.0,
        require_approval: bool = True,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        metadata: JsonObject | None = None,
        session: AsyncSession | None = None,
        available: bool = False,
    ) -> ToolData:
        """Create an imported MCP tool row without assigning it to an agent."""
        tool_data = ToolService.build_mcp_tool(
            user_id=user_id,
            name=name,
            description=description,
            mcp_config=mcp_config,
            display_name=display_name,
            tags=tags,
            group=group,
            icon=icon,
            icon_color=icon_color,
            icon_variant=icon_variant,
            animation_type=animation_type,
            timeline_source=timeline_source,
            show_in_timeline=show_in_timeline,
            show_in_panel=show_in_panel,
            execution_timeout=execution_timeout,
            require_approval=require_approval,
            evictable=evictable,
            auth=auth,
            supports_async=supports_async,
            metadata=metadata,
            available=available,
        )
        await ToolService._save_tool(tool_data, session=session)
        logger.info(f"Imported MCP tool '{name}' (ID: {tool_data.id})")
        return tool_data

    @staticmethod
    async def create_custom_api_tool(
        *,
        user_id: str,
        name: str,
        description: str,
        custom_api_config: JsonObject,
        require_approval: bool = True,
        approval_timeout: int | None = None,
        execution_timeout: float = 30.0,
        metadata: JsonObject | None = None,
        session: AsyncSession | None = None,
    ) -> ToolData:
        """Create a reviewed custom API operation without agent assignment."""
        configuration = {
            "custom_api": custom_api_config,
            "execution_timeout": execution_timeout,
            "require_approval": require_approval,
            "approval_timeout": approval_timeout,
            "auth": "service",
            "supports_async": False,
        }
        _validate_tool_runtime_contract(
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=CUSTOM_TOOL_SOURCE,
        )
        metadata_payload = {
            "ui_created": False,
            "created_via": "custom_api_integration",
            "version": 1,
            **(metadata or {}),
        }
        tool_data = ToolData(
            id=str(uuid.uuid4()),
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=CUSTOM_TOOL_SOURCE,
            is_public=True,
            metadata=metadata_payload,
        )
        await ToolService._save_tool(tool_data, session=session)
        logger.info(f"Created custom API tool '{name}' (ID: {tool_data.id})")
        return tool_data

    @staticmethod
    async def _save_tool(tool: ToolData, *, session: AsyncSession | None = None) -> bool:
        """Insert a tool row. Agent assignments live in ``agent_tools``."""
        if session is not None:
            await acquire_locks(session, [tool_lock_key(tool.name)])
            await ToolService._insert_tool_row(session, tool)
            return True

        async with write_scope(await get_database(), session) as write_session:
            await acquire_locks(write_session, [tool_lock_key(tool.name)])
            await ToolService._insert_tool_row(write_session, tool)
        return True

    @staticmethod
    async def insert_mcp_tools_in_session(session: AsyncSession, tools: list[ToolData]) -> None:
        """Insert validated MCP definitions in one statement; collisions fail the caller transaction."""
        if not tools:
            return
        rows = []
        for tool in tools:
            if tool.source != MCP_SERVER_TOOL_SOURCE:
                raise ValueError("Bulk MCP insertion requires MCP tools")
            if tool.created_at is None or tool.updated_at is None:
                raise ValueError("Bulk MCP insertion requires explicit creation and update timestamps")
            rows.append(
                {
                    "id": tool.id,
                    "created_by_user_id": tool.created_by_user_id,
                    "name": tool.name,
                    "description": tool.description,
                    "configuration": tool.configuration,
                    "created_at": tool.created_at.isoformat(),
                    "updated_at": tool.updated_at.isoformat(),
                    "available": tool.available,
                    "is_public": tool.is_public,
                    "metadata": tool.metadata,
                }
            )
        await session.execute(
            sa.text("""
                INSERT INTO tools (
                    id, created_by_user_id, name, description, function_code, configuration, source,
                    created_at, updated_at, available, is_public, archived_at, extra_metadata
                )
                SELECT id, created_by_user_id, name, description, NULL, configuration, 'mcp_server',
                    created_at, updated_at, available, is_public, NULL, metadata
                FROM jsonb_to_recordset(CAST(:tools AS jsonb)) AS imported(
                    id uuid, created_by_user_id text, name text, description text, configuration jsonb,
                    created_at timestamp, updated_at timestamp, available boolean, is_public boolean, metadata jsonb
                )
            """),
            {"tools": json.dumps(rows)},
        )

    @staticmethod
    async def _insert_tool_row(session: AsyncSession, tool: ToolData) -> None:
        await session.execute(
            sa.text("""
                INSERT INTO tools (
                    id, created_by_user_id, name, description,
                    function_code, configuration, source,
                    created_at, updated_at, available, is_public, archived_at, extra_metadata
                )
                VALUES (
                    :tool_id, :created_by_user_id, :name, :description,
                    :function_code, CAST(:configuration AS jsonb),
                    :source, :created_at, :updated_at,
                    :available, :is_public, :archived_at, CAST(:metadata AS jsonb)
                )
            """),
            {
                "tool_id": tool.id,
                "created_by_user_id": tool.created_by_user_id,
                "name": tool.name,
                "description": tool.description,
                "function_code": tool.function_code,
                "configuration": json.dumps(tool.configuration),
                "source": tool.source,
                "created_at": tool.created_at,
                "updated_at": tool.updated_at,
                "available": tool.available,
                "is_public": tool.is_public,
                "archived_at": tool.archived_at,
                "metadata": json.dumps(tool.metadata),
            },
        )

    @staticmethod
    async def get_tool(
        tool_id: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> ToolData | None:
        """Get a tool by ID."""
        if session is not None:
            return await ToolService._get_tool_in_session(session, tool_id, for_update=for_update)
        if for_update:
            raise ValueError("Locking a tool requires a caller-owned session")

        async with session_scope(await get_database(), session) as read_session:
            return await ToolService._get_tool_in_session(read_session, tool_id)

    @staticmethod
    async def _get_tool_in_session(session: AsyncSession, tool_id: str, *, for_update: bool = False) -> ToolData | None:
        # tools.id is a UUID column: any other identifier (e.g. a tool name) matches no row.
        # Callers pass both strings and driver UUID objects.
        try:
            uuid.UUID(str(tool_id))
        except ValueError:
            return None
        result = await session.execute(
            sa.text(
                "SELECT * FROM tools WHERE id = :tool_id FOR UPDATE"
                if for_update
                else "SELECT * FROM tools WHERE id = :tool_id"
            ),
            {"tool_id": tool_id},
        )
        row = result.fetchone()
        return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def get_tool_by_name(
        name: str,
        *,
        session: AsyncSession | None = None,
        include_archived: bool = False,
    ) -> ToolData | None:
        """Get an available tool by name; ``include_archived`` returns the row whatever its state."""
        if session is not None:
            return await ToolService._get_tool_by_name_in_session(session, name, include_archived=include_archived)

        async with session_scope(await get_database(), session) as read_session:
            return await ToolService._get_tool_by_name_in_session(
                read_session,
                name,
                include_archived=include_archived,
            )

    @staticmethod
    async def _get_tool_by_name_in_session(
        session: AsyncSession,
        name: str,
        *,
        include_archived: bool = False,
    ) -> ToolData | None:
        result = await session.execute(
            sa.text(
                "SELECT * FROM tools WHERE name = :name"
                if include_archived
                else "SELECT * FROM tools WHERE name = :name AND available = true AND archived_at IS NULL"
            ),
            {"name": name},
        )
        row = result.fetchone()
        return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def list_tools(
        include_system: bool = True,
        *,
        limit: int = 1000,
        session: AsyncSession | None = None,
    ) -> list[ToolData]:
        """The newest ``limit`` (default 1000) available, unarchived tools in the tenant's database.

        The cap prevents unbounded fetches when a tenant accumulates many user-created tools. To get tools for a
        specific agent, query the ``agent_tools`` junction table.
        """
        async with session_scope(await get_database(), session) as scoped_session:
            result = await scoped_session.execute(
                sa.text(_LIST_TOOLS_SQL if include_system else _LIST_NON_SYSTEM_TOOLS_SQL),
                {"limit": limit},
            )
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

    @staticmethod
    async def record_runtime_load_results(
        observations: list[tuple[ToolData, bool]], *, session: AsyncSession | None = None
    ) -> None:
        """Update changed diagnostics in one write; an older loader cannot mark a newer revision."""
        changes = []
        for row, failed in observations:
            revision = row.metadata.get("version", 1)
            if failed == (row.metadata.get("runtime_load_failed_revision") == revision):
                continue
            if row.updated_at is None:
                raise ValueError("Stored tool is missing its update timestamp")
            changes.append(
                {"id": row.id, "revision": revision, "failed": failed, "updated_at": row.updated_at.isoformat()}
            )
        if not changes:
            return
        db = await get_database()
        async with write_scope(db, session) as write_session:
            await write_session.execute(
                sa.text("""
                UPDATE tools t SET extra_metadata = CASE WHEN r.failed THEN
                    t.extra_metadata || jsonb_build_object('runtime_load_failed_revision', r.revision)
                    ELSE t.extra_metadata - 'runtime_load_failed_revision' END
                FROM jsonb_to_recordset(CAST(:changes AS jsonb))
                     AS r(id uuid, revision integer, failed boolean, updated_at timestamp)
                WHERE t.id=r.id AND t.updated_at=r.updated_at
                    AND t.revision=r.revision
            """),
                {"changes": json.dumps(changes)},
            )

    @staticmethod
    async def list_catalog_metadata(
        *,
        include_unavailable: bool,
        session: AsyncSession,
        tool_ids: list[str] | None = None,
        name: str | None = None,
    ) -> list[ToolCatalogRow]:
        """Unarchived catalog rows without executable code or credentials, optionally narrowed by id or name."""
        result = await session.execute(
            sa.text("""
            SELECT id::text AS id, name, description, source, created_by_user_id, available, is_public,
                   created_at, updated_at,
                   revision,
                   CASE WHEN extra_metadata->'runtime_load_failed_revision' = to_jsonb(revision)
                        THEN 'tool_unloadable' END AS runtime_issue,
                   (source = 'mcp_server'
                    OR (source = 'custom' AND COALESCE(configuration::jsonb ? 'custom_api', false)))
                       AS default_requires_approval,
                   (source = 'custom' AND COALESCE(configuration::jsonb ? 'custom_api', false)) AS is_custom_api,
                   CASE WHEN jsonb_typeof(configuration::jsonb) = 'object' THEN
                       (SELECT COALESCE(jsonb_object_agg(key, CASE WHEN key = 'mcp'
                           THEN jsonb_build_object('server_id', value->'server_id',
                                                   'catalog_status', value->'catalog_status')
                           ELSE value END), '{}'::jsonb)
                        FROM jsonb_each(configuration::jsonb)
                        WHERE key IN ('display_name', 'group', 'tags', 'icon', 'icon_color', 'icon_variant',
                                      'require_approval', 'approval_timeout', 'locked_arguments',
                                      'bound_arguments', 'mcp'))
                       ELSE COALESCE(configuration::jsonb, '{}'::jsonb) END AS configuration
            FROM tools
            WHERE archived_at IS NULL
              AND (available OR :include_unavailable)
              AND (CAST(:tool_ids AS uuid[]) IS NULL OR id = ANY(CAST(:tool_ids AS uuid[])))
              AND (CAST(:name AS text) IS NULL OR name = :name)
            ORDER BY created_at DESC LIMIT 1000
        """),
            {"include_unavailable": include_unavailable, "tool_ids": tool_ids, "name": name},
        )
        # A stored JSON null (or any other empty value) reads as an empty object,
        # exactly as _row_to_tool_data does for the full list.
        return [
            ToolCatalogRow(
                **{
                    **dict(row),
                    "source": validate_tool_source(row["source"]),
                    "configuration": row["configuration"] or {},
                }
            )
            for row in result.mappings()
        ]

    @staticmethod
    async def list_tools_by_names(tool_names: list[str], *, session: AsyncSession | None = None) -> list[ToolData]:
        """Return active catalog tools in requested order using one tenant session."""
        if not tool_names:
            return []
        db = None if session is not None else await get_database()
        async with session_scope(db, session) as scoped:
            result = await scoped.execute(
                sa.text(
                    "SELECT * FROM tools WHERE name = ANY(CAST(:tool_names AS text[])) "
                    "AND available = true AND archived_at IS NULL"
                ),
                {"tool_names": tool_names},
            )
            tools_by_name = {tool.name: tool for tool in map(ToolService._row_to_tool_data, result.fetchall())}
        return [tools_by_name[name] for name in tool_names if name in tools_by_name]

    @staticmethod
    async def list_tools_by_ids(tool_ids: list[str], *, session: AsyncSession | None = None) -> list[ToolData]:
        """Return the available, unarchived tools of an exact, ordered selection."""
        if not tool_ids:
            return []
        async with session_scope(await get_database(), session) as read_session:
            result = await read_session.execute(
                sa.text(
                    "SELECT * FROM tools WHERE id = ANY(CAST(:tool_ids AS uuid[])) "
                    "AND available = true AND archived_at IS NULL"
                ),
                {"tool_ids": tool_ids},
            )
            tools_by_id = {tool.id: tool for tool in map(ToolService._row_to_tool_data, result.fetchall())}
        return [tools_by_id[tool_id] for tool_id in tool_ids if tool_id in tools_by_id]

    @staticmethod
    async def set_tool_available(
        tool_id: str, available: bool, *, session: AsyncSession | None = None
    ) -> ToolData | None:
        """Set the workspace availability of an unarchived tool; ``None`` when no such tool exists.

        Without ``session`` the change commits on its own; with it, the caller owns the transaction.
        """

        async def execute(write_session: AsyncSession) -> ToolData | None:
            name = await write_session.scalar(
                sa.text("SELECT name FROM tools WHERE id = :tool_id"), {"tool_id": tool_id}
            )
            if name is None:
                return None
            await acquire_locks(write_session, [tool_lock_key(str(name))])
            if not available:
                requirements = await get_agent_tool_requirements(write_session)
                if any(name in tools for tools in requirements.values()):
                    raise RequiredToolError(f"Tool '{name}' is required by an agent's configuration")
            result = await write_session.execute(
                sa.text("""
                    UPDATE tools
                    SET available = :available, updated_at = :updated_at
                    WHERE id = :tool_id AND archived_at IS NULL
                    RETURNING *
                """),
                {"tool_id": tool_id, "available": available, "updated_at": utc_now_aware()},
            )
            row = result.fetchone()
            return ToolService._row_to_tool_data(row) if row else None

        if session is not None:
            return await execute(session)
        async with write_scope(await get_database(), session) as write_session:
            return await execute(write_session)

    @staticmethod
    async def set_tool_public(tool_id: str, is_public: bool, *, session: AsyncSession) -> ToolData | None:
        """Share an unarchived tool with the workspace or make it private to its creator; ``None`` when no such tool
        exists. The caller owns the transaction.

        A tool stays shared while an agent its creator did not create has it assigned: making it private raises
        ``ToolInUseByOtherAgents`` naming those agents and changes nothing. The check runs under the tool's row lock,
        which assignments take before inserting, so no assignment slips in between.
        """
        creator = (
            await session.execute(
                sa.text("SELECT created_by_user_id FROM tools WHERE id = :tool_id AND archived_at IS NULL FOR UPDATE"),
                {"tool_id": tool_id},
            )
        ).one_or_none()
        if creator is None:
            return None
        if not is_public:
            others = (
                await session.execute(
                    sa.text("""
                    SELECT a.id, a.name FROM agent_tools at
                    JOIN agents a ON a.id = at.agent_id AND a.archived_at IS NULL
                    WHERE at.tool_id = CAST(:tool_id AS uuid) AND at.archived_at IS NULL
                      AND a.created_by_user_id IS DISTINCT FROM :creator
                    ORDER BY a.name, a.id
                """),
                    {"tool_id": tool_id, "creator": creator.created_by_user_id},
                )
            ).all()
            if others:
                raise ToolInUseByOtherAgents([(other.id, other.name) for other in others])
        row = (
            await session.execute(
                sa.text("""
                    UPDATE tools SET is_public = :is_public, updated_at = :updated_at
                    WHERE id = :tool_id
                    RETURNING *
                """),
                {"tool_id": tool_id, "is_public": is_public, "updated_at": utc_now_aware()},
            )
        ).one()
        return ToolService._row_to_tool_data(row)

    @staticmethod
    async def set_tool_approval_config(
        tool_id: str,
        *,
        require_approval: bool,
        approval_timeout: int | None,
        session: AsyncSession | None = None,
    ) -> ToolData | None:
        """Set the workspace approval default of an unarchived tool; ``None`` when no such tool exists.

        Turning approval on removes every agent's override that turns it off, so a waiver granted while the tool
        needed no approval never outlives the new requirement. Without ``session`` the change commits on its own;
        with it, the caller owns the transaction.
        """
        if not isinstance(require_approval, bool):
            raise ValueError("require_approval must be a boolean")
        validate_approval_timeout_seconds(approval_timeout)

        async def execute(write_session: AsyncSession) -> ToolData | None:
            tool = await ToolService._get_tool_in_session(write_session, tool_id)
            if tool is None:
                return None
            await acquire_locks(write_session, [tool_lock_key(tool.name)])
            tool = await ToolService._get_tool_in_session(write_session, tool_id)
            if tool is None or tool.archived_at is not None:
                return None
            if not isinstance(tool.configuration, dict):
                raise ValueError("tools.configuration must be a JSON object")
            updated_configuration = {
                **tool.configuration,
                "require_approval": require_approval,
                "approval_timeout": approval_timeout,
            }
            result = await write_session.execute(
                sa.text("""
                    UPDATE tools
                    SET configuration = CAST(:configuration AS jsonb),
                        updated_at = :updated_at
                    WHERE id = :tool_id AND archived_at IS NULL
                    RETURNING *
                """),
                {
                    "tool_id": tool_id,
                    "configuration": json.dumps(updated_configuration),
                    "updated_at": utc_now_aware(),
                },
            )
            row = result.fetchone()
            if row is not None and require_approval and tool.configuration.get("require_approval") is not True:
                await write_session.execute(
                    sa.text("""
                        UPDATE agent_tools SET config = config - 'require_approval' - 'approval_timeout',
                            updated_at = CURRENT_TIMESTAMP
                        WHERE tool_id = CAST(:tool_id AS uuid) AND config->'require_approval' = 'false'::jsonb
                    """),
                    {"tool_id": tool_id},
                )
            return ToolService._row_to_tool_data(row) if row else None

        if session is not None:
            return await execute(session)
        async with write_scope(await get_database(), session) as write_session:
            return await execute(write_session)

    @staticmethod
    async def set_tool_argument_settings(
        tool_id: str,
        *,
        locked_arguments: Mapping[str, Any] | None,
        bound_arguments: Mapping[str, Any] | None,
        session: AsyncSession,
    ) -> ToolData | None:
        """Replace the fixed and system-value arguments of an unarchived tool; ``None`` when no such tool exists.

        Each given map is whole (an empty map removes every entry of its kind); ``None`` keeps the stored map. Both
        maps are validated together against the tool row read under the tool's lock in this transaction, so a
        definition change made earlier in the same transaction is what they are checked against. The caller owns
        the transaction.

        Raises:
            ValueError: A setting does not fit the tool's arguments, an argument is both fixed and bound, or a
                model argument is fixed to a model the workspace has not enabled.
        """
        from framework.tools.registry import tool_registry  # noqa: PLC0415  # LAYER-1: tools.registry imports this

        tool = await ToolService._get_tool_in_session(session, tool_id)
        if tool is None:
            return None
        await acquire_locks(session, [tool_lock_key(tool.name)])
        tool = await ToolService._get_tool_in_session(session, tool_id)
        if tool is None or tool.archived_at is not None:
            return None
        if not isinstance(tool.configuration, dict):
            raise ValueError("tools.configuration must be a JSON object")
        runtime = tool_registry.get_tool(tool.name) if tool.source == SYSTEM_TOOL_SOURCE else None
        if runtime is None:
            runtime = tool_runtime_from_data(tool)
        fixed = validate_locked_arguments(
            runtime,
            locked_arguments if locked_arguments is not None else tool.configuration.get(LOCKED_ARGUMENTS_KEY, {}),
        )
        if locked_arguments is not None and fixed:
            # The tenant whose database ``session`` reads, whose model settings a fixed model must be enabled in.
            tenant_id = get_current_tenant()
            if tenant_id is None:
                raise LookupError("Saving a tool's locked arguments requires a tenant context")
            await require_enabled_model_locks(runtime, fixed, tenant_id=tenant_id, session=session)
        bound = validate_bound_arguments(
            runtime,
            bound_arguments if bound_arguments is not None else tool.configuration.get(BOUND_ARGUMENTS_KEY, {}),
            locked_arguments=fixed,
        )
        updated_configuration = {
            key: value
            for key, value in tool.configuration.items()
            if key not in {LOCKED_ARGUMENTS_KEY, BOUND_ARGUMENTS_KEY}
        }
        if fixed:
            updated_configuration[LOCKED_ARGUMENTS_KEY] = fixed
        if bound:
            updated_configuration[BOUND_ARGUMENTS_KEY] = bound
        result = await session.execute(
            sa.text("""
                UPDATE tools
                SET configuration = CAST(:configuration AS jsonb),
                    updated_at = :updated_at
                WHERE id = :tool_id AND archived_at IS NULL
                RETURNING *
            """),
            {
                "tool_id": tool_id,
                "configuration": json.dumps(updated_configuration),
                "updated_at": utc_now_aware(),
            },
        )
        row = result.fetchone()
        return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def update_tool(
        tool_id: str,
        *,
        description: Any = _UNSET,
        function_code: Any = _UNSET,
        configuration_patch: JsonObject | None = None,
        metadata_patch: JsonObject | None = None,
        expected_version: int | None = None,
        session: AsyncSession | None = None,
        actor_user_id: str | None = None,
        replace_definition: bool = False,
    ) -> ToolData | None:
        """Update whitelisted user-tool fields and increment metadata version."""
        tool = await ToolService.get_tool(tool_id, session=session)
        if tool is None or tool.archived_at is not None:
            return None
        if tool.source == SYSTEM_TOOL_SOURCE:
            raise PermissionError("Cannot edit system tools")
        if replace_definition and (
            tool.source != CUSTOM_TOOL_SOURCE or tool.metadata.get("created_via") == "custom_api_integration"
        ):
            raise PermissionError("Only authored custom tool definitions can be restored")

        current_metadata = dict(tool.metadata or {})
        current_version = int(current_metadata.get("version") or 1)
        if expected_version is not None and expected_version != current_version:
            raise ToolRevisionConflict(f"Tool version conflict: expected {expected_version}, found {current_version}")

        updated_metadata = {**current_metadata, **(metadata_patch or {}), "version": current_version + 1}
        sanitized_patch = dict(configuration_patch or {})
        if "integration_dependencies" in sanitized_patch:
            sanitized_patch["integration_dependencies"] = _persist_integration_dependencies(
                sanitized_patch["integration_dependencies"],
                owner_label=f"Tool {tool.name!r}",
            )
        current_configuration = tool.configuration or {}
        if "auth" in sanitized_patch or "supports_async" in sanitized_patch:
            tool_auth = validate_tool_execution_policy(
                tool_name=tool.name,
                auth=sanitized_patch.get("auth", current_configuration.get("auth")),
                supports_async=sanitized_patch.get(
                    "supports_async",
                    current_configuration.get("supports_async", False),
                ),
            )
            sanitized_patch["auth"] = tool_auth
        preserved_configuration = {
            key: value
            for key, value in tool.configuration.items()
            if not replace_definition or key not in TOOL_CONFIGURATION_DEFINITION_FIELDS
        }
        updated_configuration = {**preserved_configuration, **sanitized_patch}
        updated_description = tool.description if description is _UNSET else description
        updated_function_code = tool.function_code if function_code is _UNSET else function_code
        _validate_tool_runtime_contract(
            name=tool.name,
            description=updated_description,
            function_code=updated_function_code,
            configuration=updated_configuration,
            source=tool.source,
        )
        await validate_custom_api_references(updated_configuration.get("integration_dependencies", []), session=session)
        set_parts = [
            "configuration = CAST(:configuration AS jsonb)",
            "extra_metadata = CAST(:metadata AS jsonb)",
            "updated_at = :updated_at",
        ]
        params: dict[str, Any] = {
            "tool_id": tool_id,
            "updated_at": utc_now_aware(),
            "configuration": json.dumps(updated_configuration),
            "metadata": json.dumps(updated_metadata),
        }
        # `is _UNSET` (not `is not None`) so an explicit `None` clears the
        # column. The endpoint only passes `_UNSET` when the field was absent
        # from the PATCH payload, so a `{"description": null}` request now
        # actually writes `description = NULL` to the row.
        if description is not _UNSET:
            set_parts.append("description = :description")
            params["description"] = description
        if function_code is not _UNSET:
            set_parts.append("function_code = :function_code")
            params["function_code"] = function_code

        params["expected_version"] = current_version
        where_parts = [
            "id = :tool_id",
            "revision = :expected_version",
        ]
        if tool.updated_at is not None:
            where_parts.append("updated_at = :expected_updated_at")
            params["expected_updated_at"] = tool.updated_at

        async def execute_update(write_session: AsyncSession) -> None:
            await acquire_locks(write_session, [tool_lock_key(tool.name)])
            result = await write_session.execute(
                sa.text(f"UPDATE tools SET {', '.join(set_parts)} WHERE {' AND '.join(where_parts)}"),  # noqa: S608  # QRY-5[literal-fragment]: set_parts/where_parts hold only fixed clause literals with bind params
                params,
            )
            if getattr(result, "rowcount", None) == 0:
                expected = expected_version if expected_version is not None else current_version
                raise ToolRevisionConflict(f"Tool version conflict: expected {expected}, lost concurrent update")
            await archive_tool_definition(write_session, tool, actor_user_id)

        if session is not None:
            await execute_update(session)
            logger.info(f"Updated tool '{tool.name}'")
            return await ToolService.get_tool(tool_id, session=session)

        async with write_scope(await get_database(), session) as write_session:
            await execute_update(write_session)
        logger.info(f"Updated tool '{tool.name}'")
        return await ToolService.get_tool(tool_id)

    @staticmethod
    async def archive_tool(tool_id: str, *, session: AsyncSession | None = None) -> bool:
        """Archive a tool with no active assignments (database isolation ensures tenant ownership).

        Acquires transaction-scoped advisory locks keyed on the tool name and
        ID so concurrent imports and assignments against the same tool can't
        slip a fresh ``agent_tools`` row in between this operation's count
        check (the caller's `count_active_assignments`) and the cascade
        below — which would otherwise wipe the brand-new assignment. The
        sister lock in ``assign_tool_to_agent`` keys off the same string.
        """
        tool = await ToolService.get_tool(tool_id, session=session)
        if not tool:
            return False
        if tool.source == SYSTEM_TOOL_SOURCE:
            raise PermissionError("Cannot archive system tools")

        owns_session = session is None
        async with session_scope(await get_database(), session) as session:
            await acquire_locks(
                session,
                [tool_lock_key(tool.name), tool_lock_key(tool_id)],
            )
            # Re-check active assignments under the lock; if a concurrent
            # assign committed before we acquired it, abort the delete and
            # surface the change to the caller.
            active = await session.execute(
                sa.text(
                    "SELECT COUNT(*) FROM agent_tools WHERE tool_id = CAST(:tool_id AS uuid) AND archived_at IS NULL"
                ),
                {"tool_id": tool_id},
            )
            if int(active.scalar() or 0) > 0:
                if owns_session:
                    await session.commit()
                logger.info(f"Skipped archiving tool '{tool.name}': active assignments exist")
                return False
            now = utc_now_aware()
            await session.execute(
                sa.text("""
                    UPDATE tools SET archived_at = :now, updated_at = :now
                    WHERE id = :tool_id AND source <> 'system' AND archived_at IS NULL
                """),
                {"tool_id": tool_id, "now": now},
            )
            await session.execute(
                sa.text("""
                    UPDATE agent_tools
                    SET archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tool_id = CAST(:tool_id AS uuid)
                """),
                {"tool_id": tool_id},
            )
            if owns_session:
                await session.commit()
        logger.info(f"Archived tool '{tool.name}'")
        return True

    @staticmethod
    async def count_active_assignments(tool_id: str, *, session: AsyncSession | None = None) -> int:
        """Count active agent assignments for a tool ID."""
        async with session_scope(await get_database(), session) as read_session:
            result = await read_session.execute(
                sa.text(
                    "SELECT COUNT(*) FROM agent_tools WHERE tool_id = CAST(:tool_id AS uuid) AND archived_at IS NULL"
                ),
                {"tool_id": tool_id},
            )
            return int(result.scalar() or 0)

    @staticmethod
    def _row_to_tool_data(row) -> ToolData:
        """Convert database row to ToolData."""
        return ToolData(
            id=str(row.id),
            created_by_user_id=str(row.created_by_user_id) if row.created_by_user_id else None,
            name=row.name,
            description=row.description,
            function_code=row.function_code,
            configuration=row.configuration or {},
            source=validate_tool_source(row.source),
            created_at=row.created_at,
            updated_at=row.updated_at,
            available=row.available,
            is_public=row.is_public,
            archived_at=row.archived_at,
            metadata=row.extra_metadata or {},
        )
