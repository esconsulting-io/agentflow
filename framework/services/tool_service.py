"""
Tool service for managing persistent user-created tools.
"""

from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.integrations.custom_api_references import validate_custom_api_references
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import validate_approval_timeout_seconds
from framework.services.agent_tool_requirements import RequiredToolError, get_agent_tool_requirements
from framework.services.execution_guard import acquire_locks, tool_lock_key
from framework.tools.auth import validate_tool_execution_policy
from framework.tools.catalog import (
    CUSTOM_TOOL_SOURCE,
    MCP_SERVER_TOOL_SOURCE,
    SYSTEM_TOOL_SOURCE,
    TOOLKIT_TOOL_SOURCE,
    ToolSource,
    validate_tool_source,
)
from framework.tools.integration_dependencies import (
    integration_dependencies_to_dicts,
    normalize_tool_integration_dependencies,
)
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.db_session import session_scope
from framework.utils.encryption import get_encryption_service

logger = get_logger()

# Sentinel for `update_tool` field arguments so callers can distinguish
# "field not provided" (skip the SQL SET clause) from "field explicitly
# set to None" (write `NULL` to the column to clear it). `None` alone
# can't carry that distinction.
_UNSET: Any = object()
_ENCRYPTED_CREDENTIALS_MARKER = "agentflow.encrypted_tool_credentials.v1"
TOOL_INACTIVE_REASON_KEY = "inactive_reason"
TOOL_INACTIVE_REASON_GLOBAL_DISABLED = "global_disabled"
TOOL_INACTIVE_REASON_DELETED = "deleted"
_MCP_TOOL_CONFIGURATION_KEYS: frozenset[str] = frozenset(
    {
        "animation_type",
        "auth",
        "display_name",
        "evictable",
        "execution_timeout",
        "group",
        "icon",
        "icon_color",
        "icon_type",
        "icon_variant",
        "integration_dependencies",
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
        "custom_api",
        "execution_timeout",
        "require_approval",
        "supports_async",
    }
)
_TOOL_METADATA_OBJECT_SQL = "CASE WHEN jsonb_typeof(extra_metadata) = 'object' THEN extra_metadata ELSE '{}'::jsonb END"


class UnencryptedToolCredentialsError(ValueError):
    """Raised when a persisted tool row carries credentials that lack the
    encrypted-blob marker.

    Subclasses ``ValueError`` so existing fail-loud callers continue to
    catch it, while letting per-row handlers (e.g. the tenant tool loader
    in ``framework.registry``) branch specifically on this case and skip
    the stale row with a warning instead of treating it as ciphertext
    corruption.
    """


def _is_encrypted_tool_credentials(value: Any) -> bool:
    return isinstance(value, dict) and value.get("__type") == _ENCRYPTED_CREDENTIALS_MARKER


def _encrypt_tool_credentials(credentials: dict[str, Any] | None) -> dict[str, Any] | None:
    if credentials is None:
        return None
    if _is_encrypted_tool_credentials(credentials):
        return credentials
    plaintext = json.dumps(credentials, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    try:
        encryption_service = get_encryption_service()
    except ValueError as exc:
        # ``EncryptionService`` raises ValueError when ``ENCRYPTION_KEY`` is
        # missing or malformed. Translate to a clearer error so a developer
        # registering a tool locally knows exactly what to set, rather than
        # getting the raw "ENCRYPTION_KEY environment variable not set"
        # message from the service constructor.
        raise ValueError(
            "Tool credentials cannot be persisted without encryption. "
            "Set the ``ENCRYPTION_KEY`` environment variable to a 64-character "
            'hex string (e.g. ``python -c "import secrets; print(secrets.token_hex(32))"``) '
            "and restart the service. Original error: " + str(exc)
        ) from exc
    ciphertext = encryption_service.encrypt(plaintext)
    return {"__type": _ENCRYPTED_CREDENTIALS_MARKER, "ciphertext": ciphertext}


def _decrypt_tool_credentials(config: dict[str, Any]) -> dict[str, Any] | None:
    credentials = config.get("credentials")
    if credentials is None:
        return None
    if not _is_encrypted_tool_credentials(credentials):
        raise UnencryptedToolCredentialsError(
            "Tool credentials are not encrypted with the expected marker. Re-save the tool to migrate the row."
        )
    ciphertext = credentials.get("ciphertext")
    if not isinstance(ciphertext, str) or not ciphertext:
        raise ValueError("Encrypted tool credentials are missing ciphertext")
    decrypted = get_encryption_service().decrypt(ciphertext)
    parsed = json.loads(decrypted)
    if not isinstance(parsed, dict):
        raise ValueError("Encrypted tool credentials must decrypt to an object")
    return parsed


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
    is_active: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.source = validate_tool_source(self.source)
        if self.created_at is None:
            self.created_at = utc_now_naive()
        if self.updated_at is None:
            self.updated_at = utc_now_naive()

    @property
    def runtime_available(self) -> bool:
        if self.source != MCP_SERVER_TOOL_SOURCE:
            return True
        from framework.mcp.models import parse_mcp_tool_configuration

        return parse_mcp_tool_configuration(self.configuration).catalog_status == "active"


@dataclass(frozen=True)
class ToolCatalogRow:
    """Read-only settings metadata, deliberately lacking executable code and credentials."""

    id: str
    name: str
    description: str | None
    source: ToolSource
    created_by_user_id: str | None
    is_active: bool
    configuration: dict[str, Any]
    default_requires_approval: bool
    is_custom_api: bool


def tool_runtime_from_data(tool_data: "ToolData"):
    """Build a runtime Tool from a persisted ToolData row.

    Single source of truth for translating persistence -> runtime so the
    /tools API and tenant lazy-load both produce identical Tool instances,
    including version/updated_at metadata used by tool info responses.
    """
    from framework.tools.tool import Tool

    config = tool_data.configuration or {}
    if tool_data.source == CUSTOM_TOOL_SOURCE and "custom_api" in config:
        from framework.integrations.custom_api_models import parse_custom_api_tool_configuration
        from framework.integrations.custom_api_runtime import CustomApiTool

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
        from framework.mcp.models import parse_mcp_tool_configuration
        from framework.mcp.runtime_tool import McpTool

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
            icon_type=config.get("icon_type"),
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

    from framework.models.approval_models import ApprovalConfig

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
        "icon_type": config.get("icon_type"),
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
        "credentials": _decrypt_tool_credentials(config),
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
    from framework.integrations.tool_dependencies import register_customer_tool_integration_dependencies

    if not raw_integration_deps:
        register_customer_tool_integration_dependencies(tool_data.name, [])
    elif uses_toolkit_deps:
        register_customer_tool_integration_dependencies(tool_data.name, raw_integration_deps)
    return tool


def _validate_tool_runtime_contract(
    *,
    name: str,
    description: str | None,
    function_code: Any,
    configuration: dict[str, Any],
    source: ToolSource = CUSTOM_TOOL_SOURCE,
) -> None:
    from framework.tools.tool import Tool

    source = validate_tool_source(source)
    if source == CUSTOM_TOOL_SOURCE and "custom_api" in configuration:
        from framework.integrations.custom_api_models import parse_custom_api_tool_configuration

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
        from framework.mcp.models import parse_mcp_tool_configuration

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
        if configuration.get("sandbox_mode") != "deno":
            raise ValueError("customer_toolkit tools require sandbox_mode='deno'")
        return
    if source == CUSTOM_TOOL_SOURCE and function_code and configuration.get("sandbox_mode") != "deno":
        raise ValueError("User-created tools require sandbox_mode='deno'")
    if configuration.get("sandbox_mode") == "deno" and (function_code or "").strip():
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
            sandbox_mode="deno",
            execution_timeout=10.0 if execution_timeout is None else execution_timeout,
            auth=configuration.get("auth"),
            supports_async=configuration.get("supports_async", False),
        )
        return
    if function_code is None:
        raise ValueError("Only remote-backed tools may persist function_code=NULL")

    require_approval = configuration.get("require_approval", False)
    if not isinstance(require_approval, bool):
        raise ValueError("configuration.require_approval must be a boolean")
    _approval_timeout_from_config(configuration)
    execution_timeout = configuration.get("execution_timeout")
    Tool(
        name=name,
        description=description or "",
        function_code=function_code,
        args_schema=configuration.get("args_schema"),
        param_descriptions=configuration.get("param_descriptions"),
        secure_execution=configuration.get("secure_execution", True),
        sandbox_mode=configuration.get("sandbox_mode", "auto"),
        execution_timeout=10.0 if execution_timeout is None else execution_timeout,
        auth=configuration.get("auth"),
        supports_async=configuration.get("supports_async", False),
        integration_dependencies=configuration.get("integration_dependencies", []),
    )


class ToolService:
    """Service for managing tools (database-per-tenant provides isolation)."""

    @staticmethod
    async def create_tool(
        user_id: str,
        name: str,
        description: str | None,
        function_code: str,
        parameters: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = None,
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        args_schema: dict[str, Any] | None = None,
        param_descriptions: dict[str, str] | None = None,
        secure_execution: bool = True,
        sandbox_mode: str = "deno",
        execution_timeout: float | None = None,
        llm_usage: dict[str, Any] | None = None,
        credentials: dict[str, Any] | None = None,
        credential_requirements: list[str] | None = None,
        client_dependencies: list[str] | None = None,
        integration_dependencies: list[dict[str, Any]] | None = None,
        require_approval: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        source: ToolSource = CUSTOM_TOOL_SOURCE,
        metadata: dict[str, Any] | None = None,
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
            "icon_type": icon_type,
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
            "credentials": _encrypt_tool_credentials(credentials),
            "credential_requirements": credential_requirements or [],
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
        now = utc_now_naive()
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
            is_active=True,
            metadata=metadata_payload,
        )

        # Save to database
        await ToolService._save_tool(tool_data, session=session)

        logger.info(f"Created persistent tool '{name}' (ID: {tool_id})")
        return tool_data

    @staticmethod
    async def replace_deleted_user_tool(
        tool_id: str,
        *,
        user_id: str,
        name: str,
        description: str | None,
        function_code: str,
        parameters: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = None,
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        args_schema: dict[str, Any] | None = None,
        param_descriptions: dict[str, str] | None = None,
        secure_execution: bool = True,
        sandbox_mode: str = "deno",
        execution_timeout: float | None = None,
        llm_usage: dict[str, Any] | None = None,
        credentials: dict[str, Any] | None = None,
        credential_requirements: list[str] | None = None,
        client_dependencies: list[str] | None = None,
        require_approval: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        source: ToolSource = CUSTOM_TOOL_SOURCE,
        metadata: dict[str, Any] | None = None,
        integration_dependencies: list[dict[str, Any]] | None = None,
        network_allowlist: list[str] | None = None,
        export_name: str | None = None,
        param_names: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> ToolData:
        """Reuse a soft-deleted tool row for a new registration with the same name."""
        source = validate_tool_source(source)
        if source == SYSTEM_TOOL_SOURCE:
            raise ValueError("source='system' is reserved for bundled tools")
        if source == MCP_SERVER_TOOL_SOURCE:
            raise ValueError("Use ToolService.create_mcp_tool() to create MCP tools")

        existing = await ToolService.get_tool(tool_id, session=session)
        if existing is None:
            raise ValueError(f"Tool {tool_id!r} not found")
        if existing.name != name:
            raise ValueError(f"Tool {tool_id!r} name mismatch: expected {name!r}, found {existing.name!r}")
        if (existing.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) != TOOL_INACTIVE_REASON_DELETED:
            raise ValueError(f"Tool {name!r} is not deleted")

        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_type": icon_type,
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
            "credentials": _encrypt_tool_credentials(credentials),
            "credential_requirements": credential_requirements or [],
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
        metadata_payload = {**(existing.metadata or {}), **(metadata or {})}
        metadata_payload.pop(TOOL_INACTIVE_REASON_KEY, None)
        metadata_payload.update(
            {
                "ui_created": True,
                "created_via": "api",
                "version": current_version + 1,
            }
        )

        now = utc_now_naive()
        params = {
            "tool_id": tool_id,
            "user_id": user_id,
            "description": description,
            "function_code": function_code,
            "configuration": json.dumps(configuration),
            "metadata": json.dumps(metadata_payload),
            "updated_at": now,
        }

        async def execute_replace(write_session: AsyncSession) -> None:
            await acquire_locks(write_session, [tool_lock_key(name)])
            await write_session.execute(
                sa.text(
                    """
                    UPDATE tools
                    SET
                        created_by_user_id = :user_id,
                        description = :description,
                        function_code = :function_code,
                        configuration = CAST(:configuration AS jsonb),
                        source = :source,
                        extra_metadata = CAST(:metadata AS jsonb),
                        is_active = true,
                        updated_at = :updated_at
                    WHERE id = :tool_id
                      AND source <> 'system'
                      AND COALESCE(extra_metadata->>'inactive_reason', '') = :deleted_reason
                    """
                ),
                {
                    **params,
                    "source": source,
                    "deleted_reason": TOOL_INACTIVE_REASON_DELETED,
                },
            )

        if session is not None:
            await execute_replace(session)
        else:
            async with (await get_database()).async_session_factory() as raw_session:
                db_session = cast(AsyncSession, raw_session)
                await execute_replace(db_session)
                await db_session.commit()

        revived = await ToolService.get_tool(tool_id, session=session)
        if revived is None or not revived.is_active:
            raise RuntimeError(f"Failed to replace deleted tool {name!r}")
        logger.info(f"Replaced deleted tool '{name}' (ID: {tool_id})")
        return revived

    @staticmethod
    async def create_mcp_tool(
        *,
        user_id: str,
        name: str,
        description: str | None,
        mcp_config: dict[str, Any],
        display_name: str | None = None,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug-2",
        icon_type: str | None = None,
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
        metadata: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
        is_active: bool = False,
    ) -> ToolData:
        """Create an imported MCP tool row without assigning it to an agent."""
        if not isinstance(is_active, bool):
            raise ValueError("is_active must be a boolean")
        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_type": icon_type,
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
        if is_active:
            metadata_payload.pop(TOOL_INACTIVE_REASON_KEY, None)
        else:
            metadata_payload[TOOL_INACTIVE_REASON_KEY] = TOOL_INACTIVE_REASON_GLOBAL_DISABLED
        metadata_payload["version"] = int(metadata_payload.get("version") or 1)

        tool_id = str(uuid.uuid4())
        now = utc_now_naive()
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
            is_active=is_active,
            metadata=metadata_payload,
        )
        await ToolService._save_tool(tool_data, session=session)
        logger.info(f"Imported MCP tool '{name}' (ID: {tool_id})")
        return tool_data

    @staticmethod
    async def create_custom_api_tool(
        *,
        user_id: str,
        name: str,
        description: str,
        custom_api_config: dict[str, Any],
        require_approval: bool = True,
        approval_timeout: int | None = None,
        execution_timeout: float = 30.0,
        metadata: dict[str, Any] | None = None,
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
            is_active=True,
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

        db = await get_database()
        async with db.async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            await acquire_locks(db_session, [tool_lock_key(tool.name)])
            await ToolService._insert_tool_row(db_session, tool)
            await db_session.commit()
        return True

    @staticmethod
    async def _insert_tool_row(session: AsyncSession, tool: ToolData) -> None:
        await session.execute(
            sa.text("""
                INSERT INTO tools (
                    id, created_by_user_id, name, description,
                    function_code, configuration, source,
                    created_at, updated_at, is_active, extra_metadata
                )
                VALUES (
                    :tool_id, :created_by_user_id, :name, :description,
                    :function_code, CAST(:configuration AS jsonb),
                    :source, :created_at, :updated_at,
                    :is_active, CAST(:metadata AS jsonb)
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
                "is_active": tool.is_active,
                "metadata": json.dumps(tool.metadata),
            },
        )

    @staticmethod
    async def get_tool(tool_id: str, *, session: AsyncSession | None = None) -> ToolData | None:
        """Get a tool by ID."""
        if session is not None:
            return await ToolService._get_tool_in_session(session, tool_id)

        async with (await get_database()).async_session_factory() as raw_session:
            return await ToolService._get_tool_in_session(cast(AsyncSession, raw_session), tool_id)

    @staticmethod
    async def _get_tool_in_session(session: AsyncSession, tool_id: str) -> ToolData | None:
        # tools.id is a UUID column: any other identifier (e.g. a tool name) matches no row.
        # Callers pass both strings and driver UUID objects.
        try:
            uuid.UUID(str(tool_id))
        except ValueError:
            return None
        result = await session.execute(sa.text("SELECT * FROM tools WHERE id = :tool_id"), {"tool_id": tool_id})
        row = result.fetchone()
        return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def get_tool_by_name(
        name: str,
        *,
        session: AsyncSession | None = None,
        include_inactive: bool = False,
    ) -> ToolData | None:
        """Get a tool by name, active-only unless ``include_inactive`` is explicit."""
        if session is not None:
            return await ToolService._get_tool_by_name_in_session(session, name, include_inactive=include_inactive)

        async with (await get_database()).async_session_factory() as raw_session:
            return await ToolService._get_tool_by_name_in_session(
                cast(AsyncSession, raw_session),
                name,
                include_inactive=include_inactive,
            )

    @staticmethod
    async def _get_tool_by_name_in_session(
        session: AsyncSession,
        name: str,
        *,
        include_inactive: bool = False,
    ) -> ToolData | None:
        active_clause = "" if include_inactive else " AND is_active = true"
        result = await session.execute(
            sa.text(f"SELECT * FROM tools WHERE name = :name{active_clause}"),
            {"name": name},
        )
        row = result.fetchone()
        return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def list_tools(
        include_system: bool = True,
        *,
        include_inactive: bool = False,
        limit: int = 1000,
        offset: int = 0,
        catalog_only: bool = False,
        catalog_runtime_names: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> list[ToolData]:
        """List tools in tenant's database.

        Bounded by ``limit`` (default 1000) to prevent unbounded fetches
        when a tenant accumulates many user-created tools. Callers that
        need to iterate the full set must paginate via ``offset``. To get
        tools for a specific agent, query the ``agent_tools`` junction
        table.
        """
        conditions: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if not include_system:
            conditions.append("source <> 'system'")
        if not include_inactive:
            conditions.append("is_active = true")

        if catalog_only:
            conditions.append(
                "(is_active = true OR source = 'system' OR extra_metadata->>'inactive_reason' = 'global_disabled')"
            )
        where_clause = " AND ".join(conditions) or "TRUE"
        projection = "*"
        if catalog_runtime_names is not None:
            params["runtime_names"] = catalog_runtime_names
            projection = """
                id, name, description, source, created_by_user_id, created_at, updated_at, is_active,
                CASE WHEN name = ANY(CAST(:runtime_names AS text[])) THEN NULL ELSE function_code END AS function_code,
                CASE WHEN name = ANY(CAST(:runtime_names AS text[])) AND jsonb_typeof(configuration::jsonb) = 'object'
                    THEN (SELECT COALESCE(jsonb_object_agg(key, CASE WHEN key = 'mcp'
                              THEN jsonb_build_object('server_id', value->'server_id') ELSE value END), '{}'::jsonb)
                          FROM jsonb_each(configuration::jsonb)
                          WHERE key IN ('require_approval', 'approval_timeout', 'mcp'))
                    ELSE configuration::jsonb END AS configuration,
                CASE WHEN name = ANY(CAST(:runtime_names AS text[])) AND jsonb_typeof(extra_metadata::jsonb) = 'object'
                    THEN (SELECT COALESCE(jsonb_object_agg(key, value), '{}'::jsonb)
                          FROM jsonb_each(extra_metadata::jsonb)
                          WHERE key IN ('version', 'inactive_reason'))
                    ELSE extra_metadata::jsonb END AS extra_metadata
            """
        async with session_scope(await get_database(), session) as scoped_session:
            result = await scoped_session.execute(
                sa.text(
                    f"SELECT {projection} FROM tools WHERE {where_clause} "
                    "ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

    @staticmethod
    async def list_catalog_metadata(*, include_inactive: bool, session: AsyncSession) -> list[ToolCatalogRow]:
        result = await session.execute(
            sa.text("""
            SELECT id::text AS id, name, description, source, created_by_user_id, is_active,
                   (source = 'mcp_server'
                    OR (source = 'custom' AND COALESCE(configuration::jsonb ? 'custom_api', false)))
                       AS default_requires_approval,
                   (source = 'custom' AND COALESCE(configuration::jsonb ? 'custom_api', false)) AS is_custom_api,
                   CASE WHEN jsonb_typeof(configuration::jsonb) = 'object' THEN
                       (SELECT COALESCE(jsonb_object_agg(key, CASE WHEN key = 'mcp'
                           THEN jsonb_build_object('server_id', value->'server_id') ELSE value END), '{}'::jsonb)
                        FROM jsonb_each(configuration::jsonb)
                        WHERE key IN ('display_name', 'group', 'tags', 'icon', 'icon_color', 'icon_variant',
                                      'require_approval', 'approval_timeout', 'mcp'))
                       ELSE COALESCE(configuration::jsonb, '{}'::jsonb) END AS configuration
            FROM tools
            WHERE (is_active OR :include_inactive)
              AND (is_active OR source = 'system' OR extra_metadata->>'inactive_reason' = 'global_disabled')
            ORDER BY created_at DESC LIMIT 1000
        """),
            {"include_inactive": include_inactive},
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
                sa.text("SELECT * FROM tools WHERE name = ANY(CAST(:tool_names AS text[])) AND is_active = true"),
                {"tool_names": tool_names},
            )
            tools_by_name = {tool.name: tool for tool in map(ToolService._row_to_tool_data, result.fetchall())}
        return [tools_by_name[name] for name in tool_names if name in tools_by_name]

    @staticmethod
    async def list_tools_by_ids(tool_ids: list[str], *, include_inactive: bool = False) -> list[ToolData]:
        """Return an exact, ordered selection; editors can retain disabled tools."""
        if not tool_ids:
            return []
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    "SELECT * FROM tools WHERE id = ANY(CAST(:tool_ids AS uuid[]))"
                    + ("" if include_inactive else " AND is_active = true")
                ),
                {"tool_ids": tool_ids},
            )
            tools_by_id = {tool.id: tool for tool in map(ToolService._row_to_tool_data, result.fetchall())}
        return [tools_by_id[tool_id] for tool_id in tool_ids if tool_id in tools_by_id]

    @staticmethod
    async def set_tool_active(tool_id: str, enabled: bool) -> ToolData | None:
        """Update the tenant-global enabled flag for a tool row."""
        async with (await get_database()).async_session_factory() as session:
            name_result = await session.execute(
                sa.text("SELECT name FROM tools WHERE id = :tool_id"),
                {"tool_id": tool_id},
            )
            name_row = name_result.fetchone()
            if name_row is None:
                return None
            await acquire_locks(session, [tool_lock_key(str(name_row.name))])
            if not enabled:
                requirements = await get_agent_tool_requirements(session)
                if any(name_row.name in tools for tools in requirements.values()):
                    raise RequiredToolError(f"Tool '{name_row.name}' is required by an agent's configuration")

            result = await session.execute(
                sa.text(f"""
                    UPDATE tools
                    SET
                        is_active = :enabled,
                        updated_at = :updated_at,
                        extra_metadata = CASE
                            WHEN :enabled THEN ({_TOOL_METADATA_OBJECT_SQL}) - 'inactive_reason'
                            ELSE jsonb_set(
                                ({_TOOL_METADATA_OBJECT_SQL}),
                                '{{inactive_reason}}',
                                to_jsonb(CAST(:inactive_reason AS text)),
                                true
                            )
                        END
                    WHERE id = :tool_id
                      AND COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason
                    RETURNING *
                """),
                {
                    "tool_id": tool_id,
                    "enabled": enabled,
                    "updated_at": utc_now_naive(),
                    "inactive_reason": TOOL_INACTIVE_REASON_GLOBAL_DISABLED,
                    "deleted_reason": TOOL_INACTIVE_REASON_DELETED,
                },
            )
            row = result.fetchone()
            await session.commit()
            return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def set_tool_approval_config(
        tool_id: str,
        *,
        require_approval: bool,
        approval_timeout: int | None,
    ) -> ToolData | None:
        """Update tenant-global approval defaults in the tool catalog row."""
        if not isinstance(require_approval, bool):
            raise ValueError("require_approval must be a boolean")
        validate_approval_timeout_seconds(approval_timeout)

        async with (await get_database()).async_session_factory() as raw_session:
            session = cast(AsyncSession, raw_session)
            tool = await ToolService._get_tool_in_session(session, tool_id)
            if tool is None:
                return None
            await acquire_locks(session, [tool_lock_key(tool.name)])
            tool = await ToolService._get_tool_in_session(session, tool_id)
            if tool is None:
                return None
            if (tool.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_DELETED:
                return None
            if not isinstance(tool.configuration, dict):
                raise ValueError("tools.configuration must be a JSON object")

            updated_configuration = {
                **tool.configuration,
                "require_approval": require_approval,
                "approval_timeout": approval_timeout,
            }
            result = await session.execute(
                sa.text("""
                    UPDATE tools
                    SET configuration = CAST(:configuration AS jsonb),
                        updated_at = :updated_at
                    WHERE id = :tool_id
                      AND COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason
                    RETURNING *
                """),
                {
                    "tool_id": tool_id,
                    "configuration": json.dumps(updated_configuration),
                    "updated_at": utc_now_naive(),
                    "deleted_reason": TOOL_INACTIVE_REASON_DELETED,
                },
            )
            row = result.fetchone()
            await session.commit()
            return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def update_tool(
        tool_id: str,
        *,
        description: Any = _UNSET,
        function_code: Any = _UNSET,
        configuration_patch: dict[str, Any] | None = None,
        metadata_patch: dict[str, Any] | None = None,
        expected_version: int | None = None,
        session: AsyncSession | None = None,
    ) -> ToolData | None:
        """Update whitelisted user-tool fields and increment metadata version."""
        tool = await ToolService.get_tool(tool_id, session=session)
        if not tool:
            return None
        if tool.source == SYSTEM_TOOL_SOURCE:
            raise PermissionError("Cannot edit system tools")

        current_metadata = dict(tool.metadata or {})
        current_version = int(current_metadata.get("version") or 1)
        if expected_version is not None and expected_version != current_version:
            raise RuntimeError(f"Tool version conflict: expected {expected_version}, found {current_version}")

        updated_metadata = {**current_metadata, **(metadata_patch or {}), "version": current_version + 1}
        sanitized_patch = dict(configuration_patch or {})
        if "credentials" in sanitized_patch:
            sanitized_patch["credentials"] = _encrypt_tool_credentials(sanitized_patch["credentials"])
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
        updated_configuration = {**(tool.configuration or {}), **sanitized_patch}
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
            "updated_at": utc_now_naive(),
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
            "COALESCE((extra_metadata->>'version')::int, 1) = :expected_version",
        ]
        if tool.updated_at is not None:
            where_parts.append("updated_at = :expected_updated_at")
            params["expected_updated_at"] = tool.updated_at

        async def execute_update(write_session: AsyncSession) -> None:
            await acquire_locks(write_session, [tool_lock_key(tool.name)])
            result = await write_session.execute(
                sa.text(f"UPDATE tools SET {', '.join(set_parts)} WHERE {' AND '.join(where_parts)}"),
                params,
            )
            if getattr(result, "rowcount", None) == 0:
                expected = expected_version if expected_version is not None else current_version
                raise RuntimeError(f"Tool version conflict: expected {expected}, lost concurrent update")

        if session is not None:
            await execute_update(session)
            logger.info(f"Updated tool '{tool.name}'")
            return await ToolService.get_tool(tool_id, session=session)

        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            try:
                await execute_update(db_session)
            except RuntimeError:
                await db_session.rollback()
                raise
            await db_session.commit()
        logger.info(f"Updated tool '{tool.name}'")
        return await ToolService.get_tool(tool_id)

    @staticmethod
    async def delete_tool(tool_id: str) -> bool:
        """Delete a tool (database isolation ensures tenant ownership).

        Acquires transaction-scoped advisory locks keyed on the tool name and
        ID so concurrent imports and assignments against the same tool can't
        slip a fresh ``agent_tools`` row in between this operation's count
        check (the caller's `count_active_assignments`) and the cascade
        below — which would otherwise wipe the brand-new assignment. The
        sister lock in ``assign_tool_to_agent`` keys off the same string.
        """
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return False
        if tool.source == SYSTEM_TOOL_SOURCE:
            raise PermissionError("Cannot delete system tools")

        async with (await get_database()).async_session_factory() as session:
            await acquire_locks(
                session,
                [tool_lock_key(tool.name), tool_lock_key(tool_id)],
            )
            # Re-check active assignments under the lock; if a concurrent
            # assign committed before we acquired it, abort the delete and
            # surface the change to the caller.
            active = await session.execute(
                sa.text("SELECT COUNT(*) FROM agent_tools WHERE tool_id = CAST(:tool_id AS uuid) AND is_active = true"),
                {"tool_id": tool_id},
            )
            if int(active.scalar() or 0) > 0:
                await session.commit()
                logger.info(f"Skipped deleting tool '{tool.name}': active assignments exist")
                return False
            await session.execute(
                sa.text(f"""
                    UPDATE tools
                    SET
                        is_active = false,
                        updated_at = :updated_at,
                        extra_metadata = jsonb_set(
                            ({_TOOL_METADATA_OBJECT_SQL}),
                            '{{inactive_reason}}',
                            to_jsonb(CAST(:inactive_reason AS text)),
                            true
                        )
                    WHERE id = :tool_id AND source <> 'system'
                """),
                {
                    "tool_id": tool_id,
                    "updated_at": utc_now_naive(),
                    "inactive_reason": TOOL_INACTIVE_REASON_DELETED,
                },
            )
            await session.execute(
                sa.text("""
                    UPDATE agent_tools
                    SET is_active = false,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE tool_id = CAST(:tool_id AS uuid)
                """),
                {"tool_id": tool_id},
            )
            await session.commit()
        logger.info(f"Soft-deleted tool '{tool.name}'")
        return True

    @staticmethod
    async def count_active_assignments(tool_id: str) -> int:
        """Count active agent assignments for a tool ID."""
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT COUNT(*) FROM agent_tools WHERE tool_id = CAST(:tool_id AS uuid) AND is_active = true"),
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
            is_active=row.is_active,
            metadata=row.extra_metadata or {},
        )
