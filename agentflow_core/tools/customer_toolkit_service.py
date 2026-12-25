"""Import tenant-owned JavaScript toolkits discovered from JSDoc."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Literal, TypedDict

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.catalog.reserved_parameters import reject_reserved_tool_parameters
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_exposure import is_tool_exposed_in_catalog
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.catalog_locks import acquire_locks, tool_lock_key
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.tool_data import ToolData
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.tool_catalog import TOOLKIT_TOOL_SOURCE
from agentflow_core.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    ParsedSandboxTool,
    parse_sandbox_tools_from_source,
    validate_module_name,
)
from agentflow_core.tools.sandbox.module_source import load_module_source
from agentflow_core.tools.tool_service import ToolService, validate_stored_argument_settings
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()

CUSTOMER_TOOLKIT_MODULE_MAX_BYTES = 500_000
CUSTOMER_TOOLKIT_EMPTY_FUNCTION_CODE = ""


class CustomerToolkitError(ValueError):
    """Raised when a customer toolkit module cannot be imported safely."""


@dataclass(frozen=True)
class ImportedToolkitTool:
    name: str
    tool_id: str
    status: Literal["created", "updated"]
    revision: int
    export_name: str


@dataclass(frozen=True)
class CustomerToolkitImportResult:
    module_name: str
    sha256: str
    s3_key: str
    tools: list[ImportedToolkitTool]


@dataclass(frozen=True)
class CustomerToolkitUninstallResult:
    module_name: str
    removed_tools: list[str]


class CustomerToolkitToolPreview(TypedDict):
    export_name: str
    name: str
    description: str
    args_schema: dict[str, object] | None
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    tags: list[str]


class CustomerToolkitPreview(TypedDict):
    valid: Literal[True]
    module_name: str
    sha256: str
    tools: list[CustomerToolkitToolPreview]


class CustomerToolkitExportedTool(TypedDict):
    """An installed toolkit tool as its stored row and import configuration describe it."""

    export_name: str
    name: str
    description: str | None
    args_schema: dict[str, object] | None
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    tags: list[str]


class CustomerToolkitExport(TypedDict):
    module_name: str
    sha256: str | None
    source: str
    tools: list[CustomerToolkitExportedTool]


class ListedCustomerToolkitTool(TypedDict):
    name: str
    id: str
    export_name: str | None
    revision: int


class ListedCustomerToolkit(TypedDict):
    module_name: str
    sha256: str | None
    s3_key: str | None
    tools: list[ListedCustomerToolkitTool]


def _require_toolkit_tenant(principal: AuthenticatedPrincipal) -> None:
    if principal.tenant_name != require_resolved_tenant_name():
        raise RuntimeError("Toolkit principal does not match the active database tenant")


def preview_customer_toolkit_source(
    source: str,
    *,
    module_name: str,
    filename: str = "module.ts",
) -> CustomerToolkitPreview:
    """Return a preview of discovered tools without touching S3 or the DB."""
    validate_module_name(module_name)
    discovered = _parse_module_source(source, filename=filename)
    _require_catalog_exposed_toolkit(discovered)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return {
        "valid": True,
        "module_name": module_name,
        "sha256": digest,
        "tools": [_preview_tool(tool) for tool in discovered],
    }


async def import_customer_toolkit(
    *,
    principal: AuthenticatedPrincipal,
    agent_id: str,
    assign_to_agent: bool = True,
    source: str,
    module_name: str,
    filename: str = "module.ts",
    session: AsyncSession | None = None,
) -> CustomerToolkitImportResult:
    """Validate, archive, and import a tenant JavaScript toolkit module."""
    _require_toolkit_tenant(principal)
    validate_module_name(module_name)
    discovered = _parse_module_source(source, filename=filename)
    _require_catalog_exposed_toolkit(discovered)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    s3_key = await _archive_module_source(
        tenant_id=principal.tenant_name,
        module_name=module_name,
        digest=digest,
        filename=filename,
        content=source.encode("utf-8"),
    )

    imported: list[ImportedToolkitTool] = []
    db = await get_database()
    async with write_scope(db, session) as session:
        await acquire_locks(session, [f"toolkit:{module_name}"])
        await _lock_tool_names_for_import(session, [tool.name for tool in discovered])
        existing_by_name = await _load_existing_module_tools(session, module_name)
        await acquire_locks(session, [tool_lock_key(tool.id) for tool in existing_by_name.values()])
        discovered_names = {tool.name for tool in discovered}

        for tool_spec in discovered:
            existing = existing_by_name.get(tool_spec.name)
            configuration = _configuration_for_tool(tool_spec)
            metadata = _metadata_for_tool(
                module_name=module_name,
                digest=digest,
                s3_key=s3_key,
                imported_by=principal.user_id,
            )
            if existing is not None:
                tool_data = await ToolService.update_tool(
                    existing.id,
                    description=tool_spec.description,
                    function_code=CUSTOMER_TOOLKIT_EMPTY_FUNCTION_CODE,
                    configuration_patch=configuration,
                    metadata_patch=metadata,
                    session=session,
                )
                if tool_data is None:
                    raise CustomerToolkitError(f"Tool disappeared during update: {tool_spec.name}")
                try:
                    validate_stored_argument_settings(tool_data)
                except ValueError as exc:
                    raise CustomerToolkitError(str(exc)) from exc
                if existing.archived_at is not None:
                    await _restore_tool(session, existing.id)
                    tool_data = await ToolService.get_tool(existing.id, session=session)
                    if tool_data is None:
                        raise CustomerToolkitError(f"Tool disappeared during restore: {tool_spec.name}")
                status: Literal["created", "updated"] = "updated"
            else:
                await _reject_conflicting_tool_name(session, tool_spec.name, module_name)
                config = _configuration_for_tool(tool_spec)
                tool_data = await ToolService.create_tool(
                    user_id=principal.user_id,
                    is_public=True,
                    name=tool_spec.name,
                    description=tool_spec.description,
                    function_code=CUSTOMER_TOOLKIT_EMPTY_FUNCTION_CODE,
                    tags=config["tags"],
                    group=config.get("group"),
                    icon=config.get("icon"),
                    timeline_source=config.get("timeline_source"),
                    show_in_timeline=config["show_in_timeline"],
                    show_in_panel=config["show_in_panel"],
                    args_schema=config["args_schema"],
                    param_descriptions=config["param_descriptions"],
                    secure_execution=True,
                    sandbox_mode="sugarbun",
                    client_dependencies=[],
                    require_approval=config["require_approval"],
                    evictable=False,
                    auth="service",
                    supports_async=True,
                    source=TOOLKIT_TOOL_SOURCE,
                    metadata=metadata,
                    integration_dependencies=config["integration_dependencies"],
                    network_allowlist=config["network_allowlist"],
                    export_name=tool_spec.export_name,
                    param_names=config["param_names"],
                    session=session,
                )
                status = "created"
            try:
                if assign_to_agent:
                    await AgentCatalogStore(db).assign_tool_to_agent(agent_id, tool_data.id, session=session)
            except ValueError as exc:
                raise CustomerToolkitError(str(exc)) from exc
            imported.append(
                ImportedToolkitTool(
                    name=tool_data.name,
                    tool_id=tool_data.id,
                    status=status,
                    revision=int((tool_data.metadata or {}).get("version") or 1),
                    export_name=tool_spec.export_name,
                )
            )

        for tool_name, existing in existing_by_name.items():
            if tool_name not in discovered_names:
                await _archive_tool(session, existing.id)

        await record_audit_event_in_session(
            session,
            tenant_name=principal.tenant_name,
            actor_user_id=principal.user_id,
            actor_principal_kind=principal.principal_kind,
            action="toolkit.import",
            resource_type="toolkit",
            resource_id=module_name,
            before={"tool_ids": sorted(tool.id for tool in existing_by_name.values() if tool.archived_at is None)},
            after={
                "source_sha256": digest,
                "tool_ids": sorted(tool.tool_id for tool in imported),
                "assigned_agent_id": agent_id if assign_to_agent else None,
            },
        )
    return CustomerToolkitImportResult(module_name=module_name, sha256=digest, s3_key=s3_key, tools=imported)


async def list_customer_toolkits(*, session: AsyncSession | None = None) -> list[ListedCustomerToolkit]:
    """List active customer toolkit modules inferred from tool metadata."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
            sa.text(
                "SELECT id::text AS id, name, extra_metadata AS metadata, "
                "configuration->>'export_name' AS export_name FROM tools "
                "WHERE source = :source AND archived_at IS NULL ORDER BY created_at DESC"
            ),
            {"source": TOOLKIT_TOOL_SOURCE},
        )
        rows = result.mappings().all()

    module_rows: dict[str, list[RowMapping]] = {}
    for tool in rows:
        metadata = tool["metadata"] or {}
        module_name = metadata.get("module_name")
        if not isinstance(module_name, str) or not module_name:
            raise CustomerToolkitError(f"Toolkit tool '{tool['name']}' is missing canonical module_name metadata")
        module_rows.setdefault(module_name, []).append(tool)

    modules: dict[str, ListedCustomerToolkit] = {}
    for module_name, tools in module_rows.items():
        if any(not is_tool_exposed_in_catalog(tool["name"]) for tool in tools):
            continue
        first_metadata = tools[0]["metadata"] or {}
        entry: ListedCustomerToolkit = {
            "module_name": module_name,
            "sha256": first_metadata.get("module_sha256"),
            "s3_key": first_metadata.get("module_s3_key"),
            "tools": [],
        }
        modules[module_name] = entry
        for tool in tools:
            metadata = tool["metadata"] or {}
            entry["tools"].append(
                {
                    "name": tool["name"],
                    "id": tool["id"],
                    "export_name": tool["export_name"],
                    "revision": int(metadata.get("version") or 1),
                }
            )
    return sorted(modules.values(), key=lambda item: item["module_name"])


async def export_customer_toolkit(module_name: str) -> CustomerToolkitExport:
    """Return archived module source and discovered tool metadata."""
    validate_module_name(module_name)
    tools = await _load_module_tools(module_name)
    if not tools:
        raise CustomerToolkitError(f"Module '{module_name}' is not installed")
    _require_catalog_exposed_installed_toolkit(module_name, tools)
    first_metadata = tools[0].metadata or {}
    source = await load_module_source(first_metadata)
    return {
        "module_name": module_name,
        "sha256": first_metadata.get("module_sha256"),
        "source": source,
        "tools": [_preview_tool_from_row(tool) for tool in tools],
    }


async def uninstall_customer_toolkit(
    module_name: str, *, principal: AuthenticatedPrincipal, session: AsyncSession | None = None
) -> CustomerToolkitUninstallResult:
    """Archive all tools imported from one module."""
    _require_toolkit_tenant(principal)
    validate_module_name(module_name)
    db = await get_database()
    async with write_scope(db, session) as session:
        await acquire_locks(session, [f"toolkit:{module_name}"])
        tools = await _load_module_tools(module_name, session=session)
        if not tools:
            raise CustomerToolkitError(f"Module '{module_name}' is not installed")
        _require_catalog_exposed_installed_toolkit(module_name, tools)
        await _lock_tool_names_for_import(session, [tool.name for tool in tools])
        removed: list[str] = []
        for tool in tools:
            await _archive_tool(session, tool.id)
            removed.append(tool.name)
        await record_audit_event_in_session(
            session,
            tenant_name=principal.tenant_name,
            actor_user_id=principal.user_id,
            actor_principal_kind=principal.principal_kind,
            action="toolkit.uninstall",
            resource_type="toolkit",
            resource_id=module_name,
            before={"tool_ids": sorted(tool.id for tool in tools)},
            after=None,
        )
    return CustomerToolkitUninstallResult(module_name=module_name, removed_tools=removed)


def _parse_module_source(source: str, *, filename: str) -> list[ParsedSandboxTool]:
    if not isinstance(source, str) or not source.strip():
        raise CustomerToolkitError("source cannot be blank")
    encoded = source.encode("utf-8")
    if len(encoded) > CUSTOMER_TOOLKIT_MODULE_MAX_BYTES:
        raise CustomerToolkitError(f"source exceeds {CUSTOMER_TOOLKIT_MODULE_MAX_BYTES} bytes")
    try:
        discovered = parse_sandbox_tools_from_source(source, filename=filename)
    except JSDocToolParserError as exc:
        raise CustomerToolkitError(str(exc)) from exc
    for tool in discovered:
        try:
            reject_reserved_tool_parameters(tool.name, tool.args_schema())
        except ValueError as exc:
            raise CustomerToolkitError(str(exc)) from exc
    return discovered


def _require_catalog_exposed_toolkit(discovered: list[ParsedSandboxTool]) -> None:
    if any(not is_tool_exposed_in_catalog(tool.name) for tool in discovered):
        raise CustomerToolkitError("Toolkit contains a tool name that is unavailable in this installation")


def _require_catalog_exposed_installed_toolkit(module_name: str, tools: list[ToolData]) -> None:
    if any(not is_tool_exposed_in_catalog(tool.name) for tool in tools):
        raise CustomerToolkitError(f"Module '{module_name}' is not installed")


def _preview_tool(tool: ParsedSandboxTool) -> CustomerToolkitToolPreview:
    return {
        "export_name": tool.export_name,
        "name": tool.name,
        "description": tool.description,
        "args_schema": tool.args_schema(),
        "integration_dependencies": tool.integration_dependencies_payload(),
        "network_allowlist": list(tool.network_allowlist),
        "tags": list(tool.tags),
    }


def _preview_tool_from_row(tool: ToolData) -> CustomerToolkitExportedTool:
    config = tool.configuration or {}
    return {
        "export_name": config["export_name"],
        "name": tool.name,
        "description": tool.description,
        "args_schema": config.get("args_schema"),
        "integration_dependencies": config.get("integration_dependencies") or [],
        "network_allowlist": config.get("network_allowlist") or [],
        "tags": config.get("tags") or [],
    }


def _configuration_for_tool(tool: ParsedSandboxTool) -> dict[str, Any]:
    return {
        "parameters": {},
        "tags": list(tool.tags),
        "group": tool.group,
        "icon": tool.icon,
        "timeline_source": tool.timeline_source or "customer_toolkit",
        "show_in_timeline": True,
        "show_in_panel": False,
        "args_schema": tool.args_schema(),
        "param_descriptions": tool.param_descriptions(),
        "secure_execution": True,
        "sandbox_mode": "sugarbun",
        "export_name": tool.export_name,
        "param_names": list(tool.param_names()),
        "integration_dependencies": tool.integration_dependencies_payload(),
        "network_allowlist": list(tool.network_allowlist),
        "client_dependencies": [],
        "require_approval": tool.require_approval,
        "evictable": False,
        "auth": "service",
        "supports_async": True,
    }


def _metadata_for_tool(
    *,
    module_name: str,
    digest: str,
    s3_key: str,
    imported_by: str,
) -> dict[str, Any]:
    return {
        "created_via": "toolkit_import",
        "ui_created": False,
        "module_name": module_name,
        "module_sha256": digest,
        "module_s3_key": s3_key,
        "imported_by_user_id": imported_by,
    }


async def _archive_module_source(
    *,
    tenant_id: str,
    module_name: str,
    digest: str,
    filename: str,
    content: bytes,
) -> str:
    extension = filename.rsplit(".", 1)[-1] if "." in filename else "ts"
    return await get_s3_service(tenant_id).upload_bytes(
        content,
        "toolkits",
        "modules",
        module_name,
        digest,
        f"module.{extension}",
        metadata={"module_name": module_name, "sha256": digest},
        content_type="text/plain; charset=utf-8",
    )


async def _archive_tool(session: AsyncSession, tool_id: str) -> None:
    await session.execute(
        sa.text(
            """
            UPDATE tools
            SET archived_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE id = :tool_id AND source = 'toolkit' AND archived_at IS NULL
            """
        ),
        {"tool_id": tool_id},
    )
    await session.execute(
        sa.text(
            """
            UPDATE agent_tools
            SET archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP),
                updated_at = CURRENT_TIMESTAMP
            WHERE tool_id = CAST(:tool_id AS uuid)
            """
        ),
        {"tool_id": tool_id},
    )


async def _restore_tool(session: AsyncSession, tool_id: str) -> None:
    await session.execute(
        sa.text(
            """
            UPDATE tools
            SET archived_at = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = :tool_id AND source = 'toolkit'
            """
        ),
        {"tool_id": tool_id},
    )


async def _lock_tool_names_for_import(session: AsyncSession, tool_names: list[str]) -> None:
    await acquire_locks(session, [tool_lock_key(tool_name) for tool_name in tool_names])


async def _load_existing_module_tools(session: AsyncSession, module_name: str) -> dict[str, ToolData]:
    result = await session.execute(
        sa.text(
            """
            SELECT *
            FROM tools
            WHERE source = :source
              AND extra_metadata->>'module_name' = :module_name
            """
        ),
        {
            "source": TOOLKIT_TOOL_SOURCE,
            "module_name": module_name,
        },
    )
    return {tool.name: tool for tool in (ToolService._row_to_tool_data(row) for row in result.fetchall())}


async def _load_module_tools(module_name: str, *, session: AsyncSession | None = None) -> list[ToolData]:
    query = sa.text(
        """
        SELECT *
        FROM tools
        WHERE archived_at IS NULL
          AND source = :source
          AND extra_metadata->>'module_name' = :module_name
        ORDER BY name ASC
        """
    )
    params = {
        "source": TOOLKIT_TOOL_SOURCE,
        "module_name": module_name,
    }
    async with session_scope(await get_database(), session) as read_session:
        result = await read_session.execute(query, params)
        return [ToolService._row_to_tool_data(row) for row in result.fetchall()]


async def _reject_conflicting_tool_name(session: AsyncSession, name: str, module_name: str) -> None:
    """Fail with a friendly error when a new toolkit tool name collides with another owner.

    Same-module toolkit tools are loaded and updated in place, so any row surfaced here is either a
    different-source tool or a toolkit tool owned by another module; both must not be silently overwritten.
    """
    result = await session.execute(
        sa.text(
            """
            SELECT source,
                   extra_metadata->>'module_name' AS module_name
            FROM tools
            WHERE name = :name
            """
        ),
        {"name": name},
    )
    row = result.first()
    if row is None:
        return
    if row.source != TOOLKIT_TOOL_SOURCE:
        raise CustomerToolkitError(f"Tool name '{name}' already exists in the {row.source} catalog")
    if row.module_name != module_name:
        raise CustomerToolkitError(f"Tool name '{name}' already exists and is not owned by module '{module_name}'")
