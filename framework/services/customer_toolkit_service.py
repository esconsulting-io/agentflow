"""Import tenant-owned JavaScript toolkits discovered from JSDoc."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MAIN_AGENT_NAME
from framework.database.connection import get_database
from framework.integrations.tool_dependencies import register_customer_tool_integration_dependencies
from framework.logging.enhanced_logger import get_logger
from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.services.s3_service import get_s3_service
from framework.services.tool_service import (
    TOOL_INACTIVE_REASON_DELETED,
    ToolData,
    ToolService,
)
from framework.tools.assignment import USER_ASSIGNMENT_SOURCE
from framework.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    ParsedSandboxTool,
    parse_sandbox_tools_from_source,
    validate_module_name,
)

logger = get_logger()

CUSTOMER_TOOLKIT_ORIGIN = "customer_toolkit"
CUSTOMER_TOOLKIT_TOOL_TYPE = "customer_toolkit"
CUSTOMER_TOOLKIT_MODULE_MAX_BYTES = 500_000
CUSTOMER_TOOLKIT_LIST_PAGE_SIZE = 1000
CUSTOMER_TOOLKIT_EMPTY_FUNCTION_CODE = ""


class CustomerToolkitError(ValueError):
    """Raised when a customer toolkit module cannot be imported safely."""


@dataclass(frozen=True)
class ImportedToolkitTool:
    name: str
    tool_id: str
    status: Literal["created", "updated"]
    assigned_agent_ids: list[str]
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


def preview_customer_toolkit_source(
    source: str,
    *,
    module_name: str,
    filename: str = "module.ts",
) -> dict[str, Any]:
    """Return a preview of discovered tools without touching S3 or the DB."""
    validate_module_name(module_name)
    discovered = _parse_module_source(source, filename=filename)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return {
        "valid": True,
        "module_name": module_name,
        "sha256": digest,
        "tools": [_preview_tool(tool) for tool in discovered],
    }


async def import_customer_toolkit(
    *,
    tenant_id: str,
    user_id: str,
    source: str,
    module_name: str,
    filename: str = "module.ts",
    target_agent_ids: list[str] | None = None,
) -> CustomerToolkitImportResult:
    """Validate, archive, and import a tenant JavaScript toolkit module."""
    validate_module_name(module_name)
    discovered = _parse_module_source(source, filename=filename)
    agent_ids = await _resolve_target_agent_ids(target_agent_ids)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    s3_key = await _archive_module_source(
        tenant_id=tenant_id,
        module_name=module_name,
        digest=digest,
        filename=filename,
        content=source.encode("utf-8"),
    )

    imported: list[ImportedToolkitTool] = []
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await _lock_tool_names_for_import(session, [tool.name for tool in discovered])
        existing_by_name = await _load_existing_module_tools(session, module_name)
        for tool_id in sorted(tool.id for tool in existing_by_name.values()):
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"tool:{tool_id}"},
            )
        discovered_names = {tool.name for tool in discovered}

        for tool_spec in discovered:
            existing = existing_by_name.get(tool_spec.name)
            configuration = _configuration_for_tool(tool_spec)
            metadata = _metadata_for_tool(
                module_name=module_name,
                digest=digest,
                s3_key=s3_key,
                export_name=tool_spec.export_name,
                imported_by=user_id,
            )
            if existing is not None:
                _ensure_existing_tool_can_be_updated(existing, module_name)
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
                if not existing.is_active:
                    await _reactivate_tool(session, existing.id, agent_ids)
                    tool_data = await ToolService.get_tool(existing.id, session=session)
                    if tool_data is None:
                        raise CustomerToolkitError(f"Tool disappeared during reactivation: {tool_spec.name}")
                status: Literal["created", "updated"] = "updated"
            else:
                config = _configuration_for_tool(tool_spec)
                tool_data = await ToolService.create_tool(
                    agent_id=agent_ids[0],
                    user_id=user_id,
                    name=tool_spec.name,
                    description=tool_spec.description,
                    function_code=CUSTOMER_TOOLKIT_EMPTY_FUNCTION_CODE,
                    tags=config["tags"],
                    group=config.get("group"),
                    icon=config.get("icon"),
                    source_type=config.get("source_type"),
                    show_in_timeline=config["show_in_timeline"],
                    show_in_panel=config["show_in_panel"],
                    args_schema=config["args_schema"],
                    param_descriptions=config["param_descriptions"],
                    secure_execution=True,
                    sandbox_mode="deno",
                    credential_requirements=[],
                    client_dependencies=[],
                    require_approval=config["require_approval"],
                    evictable=False,
                    auth="service",
                    supports_async=True,
                    tool_type=CUSTOMER_TOOLKIT_TOOL_TYPE,
                    metadata=metadata,
                    integration_dependencies=config["integration_dependencies"],
                    network_allowlist=config["network_allowlist"],
                    export_name=tool_spec.export_name,
                    param_names=config["param_names"],
                    session=session,
                )
                status = "created"
            register_customer_tool_integration_dependencies(tool_spec.name, configuration["integration_dependencies"])
            assigned_agent_ids = await _assign_tool_to_agents(agent_ids, tool_data.id, session=session)
            imported.append(
                ImportedToolkitTool(
                    name=tool_data.name,
                    tool_id=tool_data.id,
                    status=status,
                    assigned_agent_ids=assigned_agent_ids,
                    revision=int((tool_data.metadata or {}).get("version") or 1),
                    export_name=tool_spec.export_name,
                )
            )

        for tool_name, existing in existing_by_name.items():
            if tool_name not in discovered_names:
                await _deactivate_tool(session, existing.id, tool_name)

    return CustomerToolkitImportResult(module_name=module_name, sha256=digest, s3_key=s3_key, tools=imported)


async def list_customer_toolkits() -> list[dict[str, Any]]:
    """List active customer toolkit modules inferred from tool metadata."""
    rows: list[ToolData] = []
    offset = 0
    while True:
        page = await ToolService.list_tools(include_system=False, limit=CUSTOMER_TOOLKIT_LIST_PAGE_SIZE, offset=offset)
        rows.extend(page)
        if len(page) < CUSTOMER_TOOLKIT_LIST_PAGE_SIZE:
            break
        offset += CUSTOMER_TOOLKIT_LIST_PAGE_SIZE

    modules: dict[str, dict[str, Any]] = {}
    for tool in rows:
        metadata = tool.metadata or {}
        if metadata.get("origin") != CUSTOMER_TOOLKIT_ORIGIN and tool.tool_type != CUSTOMER_TOOLKIT_TOOL_TYPE:
            continue
        module_name = str(metadata.get("module_name") or metadata.get("toolkit_id") or "")
        if not module_name:
            continue
        entry = modules.setdefault(
            module_name,
            {
                "module_name": module_name,
                "sha256": metadata.get("module_sha256") or metadata.get("toolkit_sha256"),
                "s3_key": metadata.get("module_s3_key") or metadata.get("toolkit_s3_key"),
                "tools": [],
            },
        )
        entry["tools"].append(
            {
                "name": tool.name,
                "id": tool.id,
                "export_name": metadata.get("export_name"),
                "revision": int(metadata.get("version") or 1),
            }
        )
    return sorted(modules.values(), key=lambda item: item["module_name"])


async def export_customer_toolkit(module_name: str) -> dict[str, Any]:
    """Return archived module source and discovered tool metadata."""
    validate_module_name(module_name)
    tools = await _load_module_tools(module_name)
    if not tools:
        raise CustomerToolkitError(f"Module '{module_name}' is not installed")
    first_metadata = tools[0].metadata or {}
    s3_key = str(first_metadata.get("module_s3_key") or first_metadata.get("toolkit_s3_key") or "")
    if not s3_key:
        raise CustomerToolkitError(f"Module '{module_name}' is missing archived source metadata")
    tenant_id = _current_tenant_id()
    source_bytes = await get_s3_service(tenant_id).download_file(s3_key, return_content=True)
    source = source_bytes.decode("utf-8")
    return {
        "module_name": module_name,
        "sha256": first_metadata.get("module_sha256") or first_metadata.get("toolkit_sha256"),
        "source": source,
        "tools": [_preview_tool_from_row(tool) for tool in tools],
    }


async def uninstall_customer_toolkit(module_name: str) -> CustomerToolkitUninstallResult:
    """Deactivate all tools imported from one module."""
    validate_module_name(module_name)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        tools = await _load_module_tools(module_name, session=session)
        if not tools:
            raise CustomerToolkitError(f"Module '{module_name}' is not installed")
        await _lock_tool_names_for_import(session, [tool.name for tool in tools])
        removed: list[str] = []
        for tool in tools:
            await _deactivate_tool(session, tool.id, tool.name)
            register_customer_tool_integration_dependencies(tool.name, [])
            removed.append(tool.name)
    return CustomerToolkitUninstallResult(module_name=module_name, removed_tools=removed)


def _parse_module_source(source: str, *, filename: str) -> list[ParsedSandboxTool]:
    if not isinstance(source, str) or not source.strip():
        raise CustomerToolkitError("source cannot be blank")
    encoded = source.encode("utf-8")
    if len(encoded) > CUSTOMER_TOOLKIT_MODULE_MAX_BYTES:
        raise CustomerToolkitError(f"source exceeds {CUSTOMER_TOOLKIT_MODULE_MAX_BYTES} bytes")
    try:
        return parse_sandbox_tools_from_source(source, filename=filename)
    except JSDocToolParserError as exc:
        raise CustomerToolkitError(str(exc)) from exc


def _preview_tool(tool: ParsedSandboxTool) -> dict[str, Any]:
    return {
        "export_name": tool.export_name,
        "name": tool.name,
        "description": tool.description,
        "args_schema": tool.args_schema(),
        "integration_dependencies": tool.integration_dependencies_payload(),
        "network_allowlist": list(tool.network_allowlist),
        "tags": list(tool.tags),
    }


def _preview_tool_from_row(tool: ToolData) -> dict[str, Any]:
    config = tool.configuration or {}
    metadata = tool.metadata or {}
    return {
        "export_name": config.get("export_name") or metadata.get("export_name"),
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
        "source_type": tool.source_type or CUSTOMER_TOOLKIT_ORIGIN,
        "show_in_timeline": True,
        "show_in_panel": False,
        "args_schema": tool.args_schema(),
        "param_descriptions": tool.param_descriptions(),
        "secure_execution": True,
        "sandbox_mode": "deno",
        "export_name": tool.export_name,
        "param_names": list(tool.param_names()),
        "integration_dependencies": tool.integration_dependencies_payload(),
        "network_allowlist": list(tool.network_allowlist),
        "credential_requirements": [],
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
    export_name: str,
    imported_by: str,
) -> dict[str, Any]:
    return {
        "origin": CUSTOMER_TOOLKIT_ORIGIN,
        "created_via": CUSTOMER_TOOLKIT_ORIGIN,
        "ui_created": False,
        "module_name": module_name,
        "module_sha256": digest,
        "module_s3_key": s3_key,
        "export_name": export_name,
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


async def _resolve_target_agent_ids(target_agent_ids: list[str] | None) -> list[str]:
    if target_agent_ids is None:
        requested = [MAIN_AGENT_NAME]
    elif not target_agent_ids:
        raise CustomerToolkitError("target_agent_ids cannot be empty when provided")
    else:
        requested = target_agent_ids
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in requested:
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise CustomerToolkitError("target_agent_ids entries must be non-empty strings")
        if raw not in seen:
            cleaned.append(raw)
            seen.add(raw)
    resolved: list[str] = []
    db = await get_database()
    async with db.async_session_factory() as session:
        for agent_ref in cleaned:
            result = await session.execute(
                sa.text(
                    """
                    SELECT id
                    FROM agents
                    WHERE (id = :agent_ref OR lower(name) = lower(:agent_ref))
                      AND is_active = true
                    LIMIT 1
                    """
                ),
                {"agent_ref": agent_ref},
            )
            row = result.fetchone()
            if row is None:
                raise CustomerToolkitError(f"Active agent {agent_ref!r} not found")
            resolved.append(str(row.id))
    return resolved


async def _assign_tool_to_agents(agent_ids: list[str], tool_id: str, *, session: AsyncSession) -> list[str]:
    assigned: list[str] = []
    for agent_id in agent_ids:
        # Exact agent-tool replacement uses the same agent lock. Holding it
        # across the write keeps toolkit assignment from racing a user's
        # authoritative snapshot update.
        await acquire_locks(session, [agent_lock_key(agent_id), tool_lock_key(tool_id)])
        result = await session.execute(
            sa.text(
                """
                INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                SELECT a.id, CAST(:tool_id AS uuid), '{}'::jsonb, true, :assignment_source
                FROM agents a
                WHERE a.id = :agent_id AND a.is_active = true
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    is_active = true,
                    assignment_source = :assignment_source,
                    updated_at = CURRENT_TIMESTAMP
                RETURNING tool_id
                """
            ),
            {
                "agent_id": agent_id,
                "tool_id": tool_id,
                "assignment_source": USER_ASSIGNMENT_SOURCE,
            },
        )
        if result.scalar_one_or_none() is None:
            raise CustomerToolkitError(f"Active agent {agent_id!r} not found")
        assigned.append(agent_id)
    return assigned


async def _deactivate_tool(session: AsyncSession, tool_id: str, tool_name: str) -> None:
    await session.execute(
        sa.text(
            """
            UPDATE tools
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP,
                extra_metadata = jsonb_set(
                    COALESCE(extra_metadata, '{}'::jsonb),
                    '{inactive_reason}',
                    to_jsonb(CAST(:inactive_reason AS text)),
                    true
                )
            WHERE id = :tool_id AND is_system_tool = false
            """
        ),
        {
            "tool_id": tool_id,
            "inactive_reason": TOOL_INACTIVE_REASON_DELETED,
        },
    )
    await session.execute(
        sa.text(
            """
            UPDATE agent_tools
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP
            WHERE tool_id = CAST(:tool_id AS uuid)
            """
        ),
        {"tool_id": tool_id},
    )
    register_customer_tool_integration_dependencies(tool_name, [])


async def _reactivate_tool(
    session: AsyncSession,
    tool_id: str,
    agent_ids: list[str],
) -> None:
    await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
    await session.execute(
        sa.text(
            """
            UPDATE tools
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP,
                extra_metadata = COALESCE(extra_metadata, '{}'::jsonb) - 'inactive_reason'
            WHERE id = :tool_id AND is_system_tool = false
            """
        ),
        {"tool_id": tool_id},
    )
    if not agent_ids:
        return
    await session.execute(
        sa.text(
            """
            UPDATE agent_tools
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP
            WHERE tool_id = CAST(:tool_id AS uuid)
              AND agent_id = ANY(:agent_ids)
            """
        ),
        {
            "tool_id": tool_id,
            "agent_ids": agent_ids,
        },
    )


async def _lock_tool_names_for_import(session: AsyncSession, tool_names: list[str]) -> None:
    await acquire_locks(session, [tool_lock_key(tool_name) for tool_name in tool_names])


async def _load_existing_module_tools(session: AsyncSession, module_name: str) -> dict[str, ToolData]:
    result = await session.execute(
        sa.text(
            """
            SELECT *
            FROM tools
            WHERE is_system_tool = false
              AND (
                extra_metadata->>'origin' = :origin
                OR tool_type = :tool_type
              )
              AND COALESCE(extra_metadata->>'module_name', extra_metadata->>'toolkit_id') = :module_name
            """
        ),
        {
            "origin": CUSTOMER_TOOLKIT_ORIGIN,
            "tool_type": CUSTOMER_TOOLKIT_TOOL_TYPE,
            "module_name": module_name,
        },
    )
    return {tool.name: tool for tool in (ToolService._row_to_tool_data(row) for row in result.fetchall())}


async def _load_module_tools(module_name: str, *, session: AsyncSession | None = None) -> list[ToolData]:
    query = sa.text(
        """
        SELECT *
        FROM tools
        WHERE is_active = true
          AND is_system_tool = false
          AND (
            extra_metadata->>'origin' = :origin
            OR tool_type = :tool_type
          )
          AND COALESCE(extra_metadata->>'module_name', extra_metadata->>'toolkit_id') = :module_name
        ORDER BY name ASC
        """
    )
    params = {
        "origin": CUSTOMER_TOOLKIT_ORIGIN,
        "tool_type": CUSTOMER_TOOLKIT_TOOL_TYPE,
        "module_name": module_name,
    }
    if session is not None:
        result = await session.execute(query, params)
        return [ToolService._row_to_tool_data(row) for row in result.fetchall()]
    async with (await get_database()).async_session_factory() as raw_session:
        result = await raw_session.execute(query, params)
        return [ToolService._row_to_tool_data(row) for row in result.fetchall()]


def _ensure_existing_tool_can_be_updated(existing: ToolData, module_name: str) -> None:
    if existing.is_system_tool:
        raise CustomerToolkitError(f"Cannot overwrite system tool '{existing.name}'")
    metadata = existing.metadata or {}
    existing_module = metadata.get("module_name") or metadata.get("toolkit_id")
    if existing_module and existing_module != module_name:
        raise CustomerToolkitError(
            f"Tool name '{existing.name}' already exists and is not owned by module '{module_name}'"
        )


def _current_tenant_id() -> str:
    from framework.database.connection import get_current_tenant

    tenant_id = get_current_tenant()
    if not tenant_id:
        raise CustomerToolkitError("Tenant context is required")
    return tenant_id
