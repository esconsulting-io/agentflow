"""Reconcile discovered MCP catalogs with the tools already imported for a server."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.catalog.mcp_tools import ToolPersistence
from agentflow_core.database.catalog_locks import acquire_locks, tool_lock_key
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.notifications import McpServiceError, _mcp_session, _require_uuid
from agentflow_core.mcp_contract import (
    CATALOG_STATUSES,
    CatalogStatus,
    ImportedMcpTool,
    McpServerRecord,
    McpToolConfiguration,
    catalog_digest,
    index_imported_mcp_tools,
    tool_digest,
)
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.datetime_utils import utc_now_aware

_DISCOVERY_CONFIGURATION_COLUMNS = (
    "endpoint_url",
    "available",
    "auth_type",
    "tenant_context_header",
    "oauth_issuer",
    "oauth_client_id",
    "oauth_scopes",
    "oauth_resource",
    "oauth_client_secret_encrypted",
)


def _notification_token(catalog: Any) -> str | None:
    return catalog.get("notification_token") if isinstance(catalog, dict) else None


def _discovery_configuration_fingerprint(row: Any, notification_token: str | None) -> str:
    # Include stored secret identity without exposing ciphertext on the public record.
    configuration = [getattr(row, column) for column in _DISCOVERY_CONFIGURATION_COLUMNS]
    configuration.append(notification_token)
    return hashlib.sha256(json.dumps(configuration, separators=(",", ":")).encode()).hexdigest()


def _row_to_server(row: Any) -> McpServerRecord:
    return McpServerRecord(
        id=str(row.id),
        name=row.name,
        display_name=row.display_name,
        description=row.description,
        endpoint_url=row.endpoint_url,
        available=row.available,
        auth_type=getattr(row, "auth_type", "none"),
        trust_read_only_hints=row.trust_read_only_hints,
        tenant_context_header=row.tenant_context_header,
        icon=row.icon,
        oauth_issuer=getattr(row, "oauth_issuer", None),
        oauth_client_id=getattr(row, "oauth_client_id", None),
        oauth_scopes=getattr(row, "oauth_scopes", None),
        oauth_resource=getattr(row, "oauth_resource", None),
        catalog_id=row.catalog_id,
        directory_topic=row.directory_topic,
        has_oauth_client_secret=getattr(row, "oauth_client_secret_encrypted", None) is not None,
        last_catalog=row.last_catalog,
        catalog_digest=row.catalog_digest,
        last_discovered_at=row.last_discovered_at,
        discovery_configuration_fingerprint=_discovery_configuration_fingerprint(
            row, _notification_token(row.last_catalog)
        ),
    )


def _validated_catalog_tools(
    server_id: str, discovered: Iterable[DiscoveredMcpTool]
) -> dict[str, McpToolConfiguration]:
    """Validate the whole catalog before any persisted definition or access changes."""
    tools: dict[str, McpToolConfiguration] = {}
    errors: list[str] = []
    for tool in discovered:
        try:
            config = McpToolConfiguration(
                server_id=server_id,
                remote_tool_name=tool.remote_tool_name,
                input_schema=tool.input_schema,
                output_schema=tool.output_schema,
                tool_digest=tool.digest,
                catalog_status="active",
                approved_metadata={"title": tool.title, "annotations": tool.annotations},
            )
            if config.remote_tool_name in tools:
                raise ValueError("duplicate remote tool name")
            tools[config.remote_tool_name] = config
        except (TypeError, ValueError) as exc:
            errors.append(f"tool {tool.remote_tool_name!r}: {exc}")
    if errors:
        raise McpServiceError(redact_text(f"MCP server {server_id!r} catalog validation failed: " + "; ".join(errors)))
    return tools


def _index_imported_tools(tools: Iterable[Any]) -> dict[str, ImportedMcpTool]:
    try:
        return index_imported_mcp_tools(tools)
    except (TypeError, ValueError) as exc:
        raise McpServiceError(str(exc)) from exc


async def _bulk_update_imported_tool_configurations(
    session: AsyncSession,
    updates: list[dict[str, Any]],
) -> None:
    if not updates:
        return
    await session.execute(
        sa.text("""
            UPDATE tools AS tool
            SET configuration = updates.configuration,
                description = CASE WHEN updates.definition_changed THEN updates.description ELSE tool.description END,
                updated_at = :updated_at
            FROM jsonb_to_recordset(CAST(:updates AS jsonb)) AS updates(
                tool_id uuid,
                configuration jsonb,
                description text,
                definition_changed boolean
            )
            WHERE tool.id = updates.tool_id
        """),
        {
            "updates": json.dumps(updates),
            "updated_at": utc_now_aware(),
        },
    )


def _discovered_tool_from_catalog(entry: dict[str, Any]) -> DiscoveredMcpTool:
    required_fields = ("remote_tool_name", "input_schema", "tool_digest")
    missing = [field for field in required_fields if field not in entry]
    if missing:
        raise McpServiceError(f"Stored MCP catalog entry is missing required fields: {missing}")
    return DiscoveredMcpTool(
        remote_tool_name=entry["remote_tool_name"],
        title=entry.get("title"),
        description=entry.get("description"),
        input_schema=entry["input_schema"],
        output_schema=entry.get("output_schema"),
        digest=entry["tool_digest"],
        annotations=entry.get("annotations"),
    )


def _previous_approved_metadata(imported: ImportedMcpTool, previous: dict[str, Any] | None) -> dict[str, Any] | None:
    """Recover legacy metadata only from a complete snapshot proven by its approved digest."""
    fields = ("description", "input_schema", "output_schema", "remote_tool_name")
    if previous is None or any(key not in previous for key in (*fields, "title", "annotations")):
        return None
    if previous.get("tool_digest") != imported.mcp.tool_digest:
        return None
    payload = {key: previous[key] for key in fields}
    legacy_digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    current_digest = tool_digest(**{key: previous[key] for key in (*fields, "title", "annotations")})
    if imported.mcp.tool_digest not in (legacy_digest, current_digest):
        return None
    return {"title": previous["title"], "annotations": previous["annotations"]}


def _catalog_definition_changed(
    imported: ImportedMcpTool, observed: DiscoveredMcpTool, previous: dict[str, Any] | None
) -> bool:
    """Upgrade a legacy hash only with a complete, matching approved catalog snapshot."""
    if imported.mcp.tool_digest == observed.digest:
        return False
    if previous is None or previous.get("tool_digest") != imported.mcp.tool_digest:
        return True
    fields = ("description", "input_schema", "output_schema", "remote_tool_name")
    if any(key not in previous for key in (*fields, "title", "annotations")):
        return True
    encoded = json.dumps(
        {key: previous[key] for key in fields}, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != imported.mcp.tool_digest:
        return True
    return tool_digest(**{key: previous[key] for key in (*fields, "title", "annotations")}) != observed.digest


async def _reconcile_imported_catalog(
    write_session: AsyncSession,
    *,
    server_uuid: str,
    discovered_tools: dict[str, McpToolConfiguration],
    observations: dict[str, DiscoveredMcpTool],
    previous_entries: dict[str, dict[str, Any]],
    merge: bool,
) -> None:
    """Apply identical approval fencing to full catalogs and one user's partial discovery."""
    rows = await write_session.execute(
        sa.text("""
            SELECT id, name
            FROM tools
            WHERE source = 'mcp_server'
              AND configuration->'mcp'->>'server_id' = :server_id
        """),
        {"server_id": server_uuid},
    )
    catalog_rows = rows.fetchall()
    await acquire_locks(
        write_session,
        [tool_lock_key(str(row.name)) for row in catalog_rows],
    )
    # Configuration read before the locks may predate a committed user edit.
    rows = await write_session.execute(
        sa.text("""
            SELECT id, name, configuration, description,
                EXISTS (SELECT 1 FROM agent_tools WHERE tool_id = tools.id AND archived_at IS NULL) AS assigned
            FROM tools
            WHERE id = ANY(CAST(:tool_ids AS uuid[]))
              AND source = 'mcp_server'
              AND configuration->'mcp'->>'server_id' = :server_id
        """),
        {"tool_ids": [str(row.id) for row in catalog_rows], "server_id": server_uuid},
    )
    indexed_tools = _index_imported_tools(rows.fetchall())
    updates: list[dict[str, Any]] = []
    for remote_tool_name, imported_tool in indexed_tools.items():
        discovered_schema = discovered_tools.get(remote_tool_name)
        if merge and discovered_schema is None:
            continue
        changed = discovered_schema is not None and _catalog_definition_changed(
            imported_tool, observations[remote_tool_name], previous_entries.get(remote_tool_name)
        )
        needs_review = (
            discovered_schema is not None
            and imported_tool.tool.assigned
            and (changed or imported_tool.mcp.catalog_status == "needs_review")
        )
        configuration = imported_tool.configuration_with_catalog_metadata(
            "needs_review" if needs_review else ("active" if discovered_schema is not None else "unavailable"),
            title=observations[remote_tool_name].title if discovered_schema is not None else None,
            discovered_schema=None if needs_review else discovered_schema,
        )
        if needs_review and imported_tool.mcp.approved_metadata is None:
            metadata = _previous_approved_metadata(imported_tool, previous_entries.get(remote_tool_name))
            if metadata is not None:
                configuration["mcp"]["approved_metadata"] = metadata
        if imported_tool.configuration == configuration:
            continue
        updates.append(
            {
                "tool_id": str(imported_tool.tool.id),
                "configuration": configuration,
                "definition_changed": discovered_schema is not None and not needs_review,
                "description": observations[remote_tool_name].description if discovered_schema is not None else None,
            }
        )
    await _bulk_update_imported_tool_configurations(write_session, updates)


def _notified_again(expected: McpServerRecord, current: Any) -> str | None:
    """The notification that arrived while a discovery was answering an earlier one.

    That discovery is still newer than the stored catalog, unless another refresh stored one in the meantime. Refusing
    it would keep the old catalog for as long as the server sends a notification during every refresh.
    """
    answered, pending = _notification_token(expected.last_catalog), _notification_token(current.last_catalog)
    if answered is None or pending == answered or expected.last_discovered_at != current.last_discovered_at:
        return None
    return pending


def _require_current_discovery_server(
    expected: McpServerRecord, current: Any, *, notified_again: str | None = None
) -> None:
    # Other users' catalog/projection writes do not supersede the connection used for discovery.
    if (
        current is None
        or expected.discovery_configuration_fingerprint is None
        or expected.discovery_configuration_fingerprint
        != _discovery_configuration_fingerprint(
            current, _notification_token((expected if notified_again else current).last_catalog)
        )
    ):
        raise McpServiceError("MCP server changed during discovery; retry discovery against its current configuration")


class ImportedCatalogStore:
    """Read imported tools and apply catalog updates under the caller's locks."""

    @staticmethod
    async def list_imported_tools(
        server_id: str,
        *,
        include_deleted: bool = False,
        session: AsyncSession | None = None,
    ):
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def fetch(read_session: AsyncSession):
            params: dict[str, Any] = {"server_id": server_uuid}
            if include_deleted:
                statement = sa.text("""
                    SELECT *
                    FROM tools
                    WHERE source = 'mcp_server'
                      AND configuration->'mcp'->>'server_id' = :server_id
                    ORDER BY created_at DESC
                """)
            else:
                statement = sa.text("""
                    SELECT *
                    FROM tools
                    WHERE source = 'mcp_server'
                      AND configuration->'mcp'->>'server_id' = :server_id
                      AND archived_at IS NULL
                    ORDER BY created_at DESC
                """)

            result = await read_session.execute(statement, params)
            return [ToolPersistence._row_to_tool_data(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def count_imported_tools_by_server(
        server_ids: list[str],
        *,
        session: AsyncSession | None = None,
    ) -> dict[str, int]:
        server_uuids = [_require_uuid(server_id, field_name="server_ids") for server_id in server_ids]
        counts = dict.fromkeys(server_uuids, 0)
        if not server_uuids:
            return counts

        async def fetch(read_session: AsyncSession) -> dict[str, int]:
            result = await read_session.execute(
                sa.text("""
                    SELECT configuration->'mcp'->>'server_id' AS server_id,
                           COUNT(*) AS imported_tool_count
                    FROM tools
                    WHERE source = 'mcp_server'
                      AND configuration->'mcp'->>'server_id' = ANY(CAST(:server_ids AS text[]))
                      AND archived_at IS NULL
                    GROUP BY configuration->'mcp'->>'server_id'
                """),
                {"server_ids": server_uuids},
            )
            grouped = dict(counts)
            for row in result.fetchall():
                grouped[str(row.server_id)] = int(row.imported_tool_count)
            return grouped

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def mark_imported_tools_catalog_status(
        server_id: str,
        *,
        catalog_status: CatalogStatus,
        session: AsyncSession | None = None,
    ) -> None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        if catalog_status not in CATALOG_STATUSES:
            raise McpServiceError("catalog_status is not supported")

        async def update(write_session: AsyncSession) -> None:
            rows = await write_session.execute(
                sa.text("""
                    SELECT id, name
                    FROM tools
                    WHERE source = 'mcp_server'
                      AND configuration->'mcp'->>'server_id' = :server_id
                """),
                {"server_id": server_uuid},
            )
            catalog_rows = rows.fetchall()
            if not catalog_rows:
                return
            await acquire_locks(
                write_session,
                [tool_lock_key(str(row.name)) for row in catalog_rows],
            )
            rows = await write_session.execute(
                sa.text("""
                    SELECT id, name, configuration
                    FROM tools
                    WHERE id = ANY(CAST(:tool_ids AS uuid[]))
                      AND source = 'mcp_server'
                      AND configuration->'mcp'->>'server_id' = :server_id
                """),
                {"tool_ids": [str(row.id) for row in catalog_rows], "server_id": server_uuid},
            )
            indexed_tools = _index_imported_tools(rows.fetchall())
            updates = [
                {
                    "tool_id": str(imported_tool.tool.id),
                    "configuration": imported_tool.configuration_with_catalog_metadata(catalog_status),
                }
                for imported_tool in indexed_tools.values()
                if imported_tool.mcp.catalog_status != catalog_status
            ]
            await _bulk_update_imported_tool_configurations(write_session, updates)

        async with _mcp_session(session, write=True) as db_session:
            await update(db_session)

    @staticmethod
    async def update_server_catalog(
        server_id: str,
        *,
        discovery: McpDiscoveryResult,
        expected_server: McpServerRecord,
        session: AsyncSession | None = None,
    ) -> None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        payload = discovery.catalog_payload()
        discovered_tools = _validated_catalog_tools(server_uuid, discovery.tools)
        observations = {tool.remote_tool_name: tool for tool in discovery.tools}

        async def update(write_session: AsyncSession) -> None:
            current = await write_session.execute(
                sa.text(
                    f"SELECT last_catalog, last_discovered_at, {', '.join(_DISCOVERY_CONFIGURATION_COLUMNS)} "  # noqa: S608  # QRY-5[module-constant]: `_DISCOVERY_CONFIGURATION_COLUMNS` is a module-level column tuple
                    "FROM mcp_servers WHERE id = :server_id FOR UPDATE"
                ),
                {"server_id": server_uuid},
            )
            current_row = current.fetchone()
            notified_again = _notified_again(expected_server, current_row) if current_row is not None else None
            _require_current_discovery_server(expected_server, current_row, notified_again=notified_again)
            assert current_row is not None
            # The next poll answers a notification that this discovery may have missed.
            stored = payload | {"notification_token": notified_again} if notified_again else payload
            previous_entries = (
                {entry["remote_tool_name"]: entry for entry in current_row.last_catalog["tools"]}
                if isinstance(current_row.last_catalog, dict) and "tools" in current_row.last_catalog
                else {}
            )
            await write_session.execute(
                sa.text("""
                    UPDATE mcp_servers
                    SET
                        last_catalog = CAST(:last_catalog AS jsonb),
                        catalog_digest = :catalog_digest,
                        last_discovered_at = :last_discovered_at,
                        updated_at = :updated_at
                    WHERE id = :server_id
                """),
                {
                    "server_id": server_uuid,
                    "last_catalog": json.dumps(stored),
                    "catalog_digest": discovery.catalog_digest,
                    "last_discovered_at": utc_now_aware(),
                    "updated_at": utc_now_aware(),
                },
            )
            await _reconcile_imported_catalog(
                write_session,
                server_uuid=server_uuid,
                discovered_tools=discovered_tools,
                observations=observations,
                previous_entries=previous_entries,
                merge=False,
            )

        async with _mcp_session(session, write=True) as db_session:
            await update(db_session)

    @staticmethod
    async def merge_user_discovery_into_catalog(
        server_id: str,
        *,
        discovery: McpDiscoveryResult,
        expected_server: McpServerRecord,
        session: AsyncSession | None = None,
    ) -> None:
        """Merge one user's observations without treating absence as tenant-wide removal."""
        server_uuid = _require_uuid(server_id, field_name="server_id")
        discovered_tools = _validated_catalog_tools(server_uuid, discovery.tools)
        observations = {tool.remote_tool_name: tool for tool in discovery.tools}

        async def merge(write_session: AsyncSession) -> None:
            current_result = await write_session.execute(
                sa.text(
                    f"SELECT last_catalog, {', '.join(_DISCOVERY_CONFIGURATION_COLUMNS)} "  # noqa: S608  # QRY-5[module-constant]: `_DISCOVERY_CONFIGURATION_COLUMNS` is a module-level column tuple
                    "FROM mcp_servers WHERE id = :server_id FOR UPDATE"
                ),
                {"server_id": server_uuid},
            )
            current = current_result.fetchone()
            if current is None:
                raise McpServiceError(f"MCP server '{server_id}' was not found")
            _require_current_discovery_server(expected_server, current)
            existing_payload = current.last_catalog if isinstance(current.last_catalog, dict) else None
            previous_entries = (
                {entry["remote_tool_name"]: entry for entry in existing_payload["tools"]}
                if existing_payload is not None and "tools" in existing_payload
                else {}
            )
            entries_by_name: dict[str, dict[str, Any]] = {}
            if existing_payload is not None:
                existing_entries = existing_payload.get("tools")
                if not isinstance(existing_entries, list):
                    raise McpServiceError("Stored MCP catalog tools must be a list")
                for entry in existing_entries:
                    if not isinstance(entry, dict):
                        raise McpServiceError("Stored MCP catalog entries must be objects")
                    parsed = _discovered_tool_from_catalog(entry)
                    entries_by_name[parsed.remote_tool_name] = parsed.catalog_entry()
            for tool in discovery.tools:
                entries_by_name[tool.remote_tool_name] = tool.catalog_entry()
            merged_entries = [entries_by_name[name] for name in sorted(entries_by_name)]
            merged_digest = catalog_digest(merged_entries)
            payload = {
                "catalog_digest": merged_digest,
                "protocol_version": discovery.protocol_version,
                "server_name": discovery.server_name,
                "server_version": discovery.server_version,
                "tools": merged_entries,
            }
            now = utc_now_aware()
            await write_session.execute(
                sa.text("""
                    UPDATE mcp_servers
                    SET last_catalog = CAST(:last_catalog AS jsonb),
                        catalog_digest = :catalog_digest,
                        last_discovered_at = :last_discovered_at,
                        updated_at = :updated_at
                    WHERE id = :server_id
                """),
                {
                    "server_id": server_uuid,
                    "last_catalog": json.dumps(payload),
                    "catalog_digest": merged_digest,
                    "last_discovered_at": now,
                    "updated_at": now,
                },
            )
            await _reconcile_imported_catalog(
                write_session,
                server_uuid=server_uuid,
                discovered_tools=discovered_tools,
                observations=observations,
                previous_entries=previous_entries,
                merge=True,
            )

        async with _mcp_session(session, write=True) as db_session:
            await merge(db_session)
