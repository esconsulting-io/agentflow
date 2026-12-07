"""Tenant-scoped MCP server, credential, discovery, and import service."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MCP_CATALOG_MAX_CACHE_SECONDS, MCP_TOOL_PROJECTION_MAX_STALE_SECONDS
from framework.database.connection import get_database
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.identity.principal import AuthenticatedPrincipal
from framework.logging.enhanced_logger import get_logger
from framework.mcp.catalog import mcp_tool_requires_approval
from framework.mcp.client import DiscoveredMcpTool, McpDiscoveryResult, StreamableHttpMcpClient
from framework.mcp.credentials import (
    McpCredentialRecord,
    McpCredentialSummaryRecord,
    decrypt_mcp_server_secret,
    encrypt_mcp_credential_payload,
    encrypt_mcp_server_secret,
    validate_mcp_credential_payload,
)
from framework.mcp.models import (
    AUTH_TYPES,
    CATALOG_STATUSES,
    CREDENTIAL_SCOPES,
    AuthType,
    CatalogStatus,
    CredentialScope,
    ImportedMcpTool,
    McpServerRecord,
    McpServerSummaryRecord,
    McpToolConfiguration,
    build_agentflow_tool_name,
    catalog_digest,
    credential_scope_for_auth_type,
    index_imported_mcp_tools,
    parse_oauth_expires_at,
    tool_digest,
    validate_https_url,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_uuid_string,
)
from framework.security.redaction import redact_text
from framework.services.catalog_audit_service import record_catalog_mutation
from framework.services.execution_locks import acquire_locks, agent_lock_key, tool_lock_key
from framework.services.tool_service import ToolData, ToolService
from framework.tools.tool import reject_reserved_tool_parameters
from framework.utils.datetime_utils import utc_now_naive


@asynccontextmanager
async def _mcp_session(session: AsyncSession | None, *, write: bool = False) -> AsyncIterator[AsyncSession]:
    """Own only sessions opened here; caller transactions retain their commit boundary."""
    if session is not None:
        yield session
        return
    async with (await get_database()).async_session_factory() as owned:
        yield cast(AsyncSession, owned)
        if write:
            await owned.commit()


class McpServiceError(RuntimeError):
    """Raised for MCP management contract violations."""


class McpToolAlreadyImportedError(McpServiceError):
    """Raised when the requested remote tool is already imported for the server."""


logger = get_logger()

_UNSET = object()
OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED = "client_setup_changed"
STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT = (
    "Changing the OAuth issuer or client ID requires replacing or clearing the stored client secret"
)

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


def _discovery_configuration_fingerprint(row: Any) -> str:
    # Include stored secret identity without exposing ciphertext on the public record.
    configuration = [getattr(row, column) for column in _DISCOVERY_CONFIGURATION_COLUMNS]
    catalog = getattr(row, "last_catalog", None)
    configuration.append(catalog.get("notification_token") if isinstance(catalog, dict) else None)
    return hashlib.sha256(json.dumps(configuration, separators=(",", ":")).encode()).hexdigest()


def _require_uuid(value: str, *, field_name: str) -> str:
    try:
        return validate_uuid_string(value, field_name=field_name)
    except ValueError as exc:
        raise McpServiceError(str(exc)) from exc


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
        discovery_configuration_fingerprint=_discovery_configuration_fingerprint(row),
    )


def _row_to_credential(row: Any) -> McpCredentialRecord:
    return McpCredentialRecord(
        id=str(row.id),
        server_id=str(row.server_id),
        credential_scope=row.credential_scope,
        user_id=row.user_id,
        auth_type=row.auth_type,
        encrypted_payload=row.encrypted_payload,
        status=row.status,
        background_safe=row.background_safe,
        refreshable=row.refreshable,
        token_expires_at=getattr(row, "token_expires_at", None),
        oauth_grant_id=(str(row.oauth_grant_id) if getattr(row, "oauth_grant_id", None) is not None else None),
        tool_projection_refreshed_at=getattr(row, "tool_projection_refreshed_at", None),
        tool_projection_refresh_after=row.tool_projection_refresh_after,
        created_at=getattr(row, "created_at", None),
        updated_at=getattr(row, "updated_at", None),
    )


def _row_to_credential_summary(row: Any) -> McpCredentialSummaryRecord:
    return McpCredentialSummaryRecord(
        server_id=str(row.server_id),
        credential_scope=row.credential_scope,
        user_id=row.user_id,
        auth_type=row.auth_type,
        status=row.status,
        background_safe=row.background_safe,
        refreshable=row.refreshable,
    )


def _oauth_token_expires_at(*, auth_type: str, payload: dict[str, Any] | None) -> Any:
    """Return a naive UTC datetime for the queryable ``token_expires_at`` column.

    For oauth payloads, parses ``tokens.expires_at`` (strict ISO-8601 UTC). All
    other auth types persist NULL.
    """
    if auth_type != "oauth" or not isinstance(payload, dict):
        return None
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        return None
    raw_expires_at = tokens.get("expires_at")
    if raw_expires_at is None:
        return None
    try:
        parsed = parse_oauth_expires_at(raw_expires_at)
    except ValueError as exc:
        raise McpServiceError(str(exc)) from exc
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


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
            "updated_at": utc_now_naive(),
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
                EXISTS (SELECT 1 FROM agent_tools WHERE tool_id = tools.id AND is_active = true) AS assigned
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


def _require_current_discovery_server(expected: McpServerRecord, current: Any) -> None:
    # Other users' catalog/projection writes do not supersede the connection used for discovery.
    if (
        current is None
        or expected.discovery_configuration_fingerprint is None
        or expected.discovery_configuration_fingerprint != _discovery_configuration_fingerprint(current)
    ):
        raise McpServiceError("MCP server changed during discovery; retry discovery against its current configuration")


def _server_update_invalidates_imported_tools(current: McpServerRecord, updated: McpServerRecord) -> bool:
    return updated.endpoint_url != current.endpoint_url or updated.auth_type != current.auth_type


def _oauth_client_setup_changed(
    current: McpServerRecord,
    updated: McpServerRecord,
    *,
    oauth_client_secret: Any,
) -> bool:
    """Return whether an OAuth server keeps OAuth but changes the client users connected with.

    A provided secret always counts: the stored ciphertext cannot be compared with
    the new value. Clearing a secret that was never stored changes nothing.
    """
    if current.auth_type != "oauth" or updated.auth_type != "oauth":
        return False
    secret_rewritten = oauth_client_secret is not _UNSET and (
        oauth_client_secret is not None or current.has_oauth_client_secret
    )
    return (
        updated.oauth_issuer != current.oauth_issuer
        or updated.oauth_client_id != current.oauth_client_id
        or updated.oauth_scopes != current.oauth_scopes
        or secret_rewritten
    )


async def _require_reconnect_after_oauth_client_change(server_id: str, *, session: AsyncSession) -> None:
    """Stop every user grant and pending connect flow that was issued for the previous client."""
    now = utc_now_naive()
    await session.execute(
        sa.text("""
            UPDATE mcp_credentials
            SET status = 'needs_reauth', updated_at = :updated_at
            WHERE server_id = :server_id
              AND auth_type = 'oauth'
              AND credential_scope = 'user'
              AND status IN ('active', 'pending_projection')
        """),
        {"server_id": server_id, "updated_at": now},
    )
    await session.execute(
        sa.text("""
            UPDATE mcp_oauth_states
            SET flow_status = 'failed', failure_reason = :failure_reason, consumed_at = :consumed_at
            WHERE server_id = :server_id
              AND flow_status = 'pending'
              AND consumed_at IS NULL
        """),
        {"server_id": server_id, "failure_reason": OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED, "consumed_at": now},
    )


def _validate_auth_type(auth_type: str) -> AuthType:
    if auth_type not in AUTH_TYPES:
        raise McpServiceError("auth_type is not supported")
    return cast(AuthType, auth_type)


class McpService:
    """Management service for tenant-local MCP configuration."""

    @staticmethod
    async def invalidate_notified_catalog(*, server_id: str, credential_id: str, endpoint: str) -> None:
        """Expire only the catalog authority bound to the notifying transport; never import or assign."""
        async with (await get_database()).async_session_factory() as session:
            server = await session.execute(
                sa.text("SELECT auth_type FROM mcp_servers WHERE id = :id AND endpoint_url = :endpoint FOR UPDATE"),
                {"id": _require_uuid(server_id, field_name="server_id"), "endpoint": endpoint},
            )
            auth_type = server.scalar_one_or_none()
            if auth_type is None:
                return
            if auth_type == "oauth":
                await session.execute(
                    sa.text("""
                        UPDATE mcp_credentials SET tool_projection_refreshed_at = NULL, updated_at = :notified_at
                        WHERE id = :credential_id AND server_id = :server_id
                          AND auth_type = 'oauth' AND credential_scope = 'user'
                    """),
                    {
                        "credential_id": _require_uuid(credential_id, field_name="credential_id"),
                        "server_id": server_id,
                        "notified_at": utc_now_naive(),
                    },
                )
            else:
                await session.execute(
                    sa.text("""
                        UPDATE mcp_servers SET last_catalog =
                            COALESCE(last_catalog, '{}'::jsonb) || CAST(:notification AS jsonb)
                        WHERE id = :server_id
                    """),
                    {"server_id": server_id, "notification": json.dumps({"notification_token": str(uuid.uuid4())})},
                )
            await session.commit()

    @staticmethod
    async def list_notified_servers(*, limit: int) -> list[McpServerRecord]:
        """Load bounded non-OAuth catalogs due after a notification or freshness hint."""
        async with (await get_database()).async_session_factory() as session:
            rows = await session.execute(
                sa.text(
                    "SELECT id FROM mcp_servers WHERE available = true AND auth_type != 'oauth' "
                    "AND (last_catalog ? 'notification_token' OR (last_catalog ? 'cache_ttl_ms' "
                    "AND last_discovered_at + interval '1 millisecond' * LEAST("
                    "CAST(last_catalog->>'cache_ttl_ms' AS numeric), :max_cache_ms) <= timezone('utc', now()))) "
                    "ORDER BY last_discovered_at ASC NULLS FIRST, id LIMIT :limit"
                ),
                {"limit": limit, "max_cache_ms": MCP_CATALOG_MAX_CACHE_SECONDS * 1000},
            )
            ids = [str(row.id) for row in rows]
        return await McpService.list_servers_by_ids(ids)

    @staticmethod
    async def resolve_user_visible_tool_names(
        tools: Iterable[Any],
        *,
        user_id: str | None,
        session: AsyncSession | None = None,
    ) -> set[str]:
        """Return MCP runtime names visible to one authenticated user.

        Non-OAuth servers remain tenant-visible. OAuth tools require all of:
        an active user credential, a user-specific discovery row, and an exact
        remote-name/schema-digest match with the tenant-imported tool.
        """
        imported: list[tuple[str, McpToolConfiguration]] = []
        for tool in tools:
            config = getattr(tool, "mcp_config", None)
            if not isinstance(config, McpToolConfiguration):
                continue
            imported.append((str(tool.name), config))
        if not imported:
            return set()
        if user_id is not None and (not isinstance(user_id, str) or not user_id or user_id != user_id.strip()):
            raise McpServiceError("user_id must be a non-empty unpadded string")

        server_ids = sorted({_require_uuid(config.server_id, field_name="server_id") for _name, config in imported})
        projection_valid_after = utc_now_naive() - timedelta(seconds=MCP_TOOL_PROJECTION_MAX_STALE_SECONDS)

        async def fetch(read_session: AsyncSession) -> set[str]:
            result = await read_session.execute(
                sa.text("""
                    SELECT
                        CAST(server.id AS text) AS server_id,
                        server.auth_type,
                        credential.id IS NOT NULL AS has_active_user_credential,
                        access.remote_tool_name,
                        access.tool_digest
                    FROM mcp_servers AS server
                    LEFT JOIN mcp_credentials AS credential
                      ON credential.server_id = server.id
                     AND credential.auth_type = 'oauth'
                     AND credential.credential_scope = 'user'
                     AND credential.user_id = CAST(:user_id AS text)
                     AND credential.status = 'active'
                     AND credential.tool_projection_refreshed_at > :projection_valid_after
                    LEFT JOIN mcp_user_tool_access AS access
                      ON access.server_id = server.id
                     AND access.user_id = CAST(:user_id AS text)
                     AND access.credential_grant_id = credential.oauth_grant_id
                    WHERE server.id = ANY(CAST(:server_ids AS uuid[]))
                      AND server.available
                """),
                {
                    "server_ids": server_ids,
                    "user_id": user_id,
                    "projection_valid_after": projection_valid_after,
                },
            )
            server_auth: dict[str, str] = {}
            active_oauth_servers: set[str] = set()
            access_keys: set[tuple[str, str, str]] = set()
            for row in result.fetchall():
                server_id = str(row.server_id)
                server_auth[server_id] = str(row.auth_type)
                if bool(row.has_active_user_credential):
                    active_oauth_servers.add(server_id)
                if isinstance(row.remote_tool_name, str) and isinstance(row.tool_digest, str):
                    access_keys.add((server_id, row.remote_tool_name, row.tool_digest))

            visible: set[str] = set()
            for runtime_name, config in imported:
                if config.catalog_status != "active":
                    continue
                auth_type = server_auth.get(config.server_id)
                if auth_type is None:
                    continue
                if auth_type != "oauth":
                    visible.add(runtime_name)
                    continue
                access_key = (config.server_id, config.remote_tool_name, config.tool_digest)
                if config.server_id in active_oauth_servers and access_key in access_keys:
                    visible.add(runtime_name)
            return visible

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def user_tool_access_snapshot(
        *, server_id: str, user_id: str, credential_grant_id: str, session: AsyncSession | None = None
    ) -> frozenset[tuple[str, str]]:
        """Load one grant's fresh name/digest pairs once for an executing turn."""
        async with _mcp_session(session) as db_session:
            rows = await db_session.execute(
                sa.text("""
                    SELECT access.remote_tool_name, access.tool_digest
                    FROM mcp_user_tool_access access JOIN mcp_credentials credential
                      ON credential.server_id = access.server_id AND credential.user_id = access.user_id
                     AND credential.oauth_grant_id = access.credential_grant_id
                    WHERE access.server_id = CAST(:server_id AS uuid) AND access.user_id = :user_id
                      AND access.credential_grant_id = CAST(:grant_id AS uuid)
                      AND credential.credential_scope = 'user' AND credential.auth_type = 'oauth'
                      AND credential.status = 'active' AND credential.tool_projection_refreshed_at > :valid_after
                """),
                {
                    "server_id": _require_uuid(server_id, field_name="server_id"),
                    "user_id": user_id,
                    "grant_id": _require_uuid(credential_grant_id, field_name="credential_grant_id"),
                    "valid_after": utc_now_naive() - timedelta(seconds=MCP_TOOL_PROJECTION_MAX_STALE_SECONDS),
                },
            )
            return frozenset((row.remote_tool_name, row.tool_digest) for row in rows)

    @staticmethod
    async def user_can_access_tool(
        tool: Any,
        *,
        user_id: str,
        credential_grant_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        """Check one exact OAuth tool projection at the execution boundary."""
        config = getattr(tool, "mcp_config", None)
        if not isinstance(config, McpToolConfiguration):
            return False
        access = await McpService.user_tool_access_snapshot(
            server_id=config.server_id, user_id=user_id, credential_grant_id=credential_grant_id, session=session
        )
        return (config.remote_tool_name, config.tool_digest) in access

    @staticmethod
    async def replace_user_tool_access(
        *,
        server_id: str,
        user_id: str,
        credential_grant_id: str,
        discovery: McpDiscoveryResult,
        session: AsyncSession | None = None,
        expected_credential_updated_at: datetime | None = None,
    ) -> None:
        """Atomically replace one user's observed OAuth MCP tool catalog."""
        server_uuid = _require_uuid(server_id, field_name="server_id")
        if not isinstance(user_id, str) or not user_id or user_id != user_id.strip():
            raise McpServiceError("user_id must be a non-empty unpadded string")
        discovered_at = utc_now_naive()
        refresh_after = (
            discovered_at + timedelta(milliseconds=min(discovery.cache_ttl_ms, MCP_CATALOG_MAX_CACHE_SECONDS * 1000))
            if discovery.cache_ttl_ms is not None
            else None
        )
        access_rows = [
            {
                "remote_tool_name": tool.remote_tool_name,
                "tool_digest": tool.digest,
            }
            for tool in discovery.tools
        ]

        async def replace(write_session: AsyncSession) -> None:
            credential = await write_session.execute(
                sa.text("""
                    SELECT id
                    FROM mcp_credentials
                    WHERE server_id = :server_id
                      AND credential_scope = 'user'
                      AND user_id = :user_id
                      AND auth_type = 'oauth'
                      AND status IN ('active', 'pending_projection')
                      AND oauth_grant_id = CAST(:credential_grant_id AS uuid)
                      AND (CAST(:expected_credential_updated_at AS timestamp) IS NULL
                           OR updated_at = CAST(:expected_credential_updated_at AS timestamp))
                    FOR SHARE
                """),
                {
                    "server_id": server_uuid,
                    "user_id": user_id,
                    "credential_grant_id": _require_uuid(credential_grant_id, field_name="credential_grant_id"),
                    "expected_credential_updated_at": expected_credential_updated_at,
                },
            )
            if credential.first() is None:
                raise McpServiceError("OAuth credential changed before its user tool projection was stored")
            await write_session.execute(
                sa.text("""
                    DELETE FROM mcp_user_tool_access
                    WHERE server_id = :server_id
                      AND user_id = :user_id
                """),
                {"server_id": server_uuid, "user_id": user_id},
            )
            if access_rows:
                await write_session.execute(
                    sa.text("""
                        INSERT INTO mcp_user_tool_access (
                            server_id, user_id, remote_tool_name, tool_digest,
                            credential_grant_id, discovered_at
                        )
                        SELECT
                            :server_id,
                            :user_id,
                            access.remote_tool_name,
                            access.tool_digest,
                            CAST(:credential_grant_id AS uuid),
                            :discovered_at
                        FROM jsonb_to_recordset(CAST(:access_rows AS jsonb)) AS access(
                            remote_tool_name text,
                            tool_digest text
                        )
                    """),
                    {
                        "server_id": server_uuid,
                        "user_id": user_id,
                        "discovered_at": discovered_at,
                        "credential_grant_id": credential_grant_id,
                        "access_rows": json.dumps(access_rows),
                    },
                )
            refreshed = await write_session.execute(
                sa.text("""
                    UPDATE mcp_credentials
                    SET tool_projection_refreshed_at = :discovered_at,
                        tool_projection_refresh_after = :refresh_after
                    WHERE server_id = :server_id
                      AND credential_scope = 'user'
                      AND user_id = :user_id
                      AND auth_type = 'oauth'
                      AND oauth_grant_id = CAST(:credential_grant_id AS uuid)
                """),
                {
                    "server_id": server_uuid,
                    "user_id": user_id,
                    "discovered_at": discovered_at,
                    "refresh_after": refresh_after,
                    "credential_grant_id": credential_grant_id,
                },
            )
            if getattr(refreshed, "rowcount", 0) != 1:
                raise McpServiceError("OAuth credential changed before its user tool projection was finalized")

        async with _mcp_session(session, write=True) as db_session:
            await replace(db_session)

    @classmethod
    async def discover_user_tools(
        cls,
        server_id: str,
        *,
        user_id: str,
        credential_grant_id: str,
        headers: dict[str, str] | None = None,
        session: AsyncSession | None = None,
    ) -> McpDiscoveryResult:
        """Merge neutral definitions and replace only one OAuth user's access projection."""
        server = await cls.get_server(server_id, session=session)
        if server is None:
            raise McpServiceError(f"MCP server '{server_id}' was not found")
        if not server.available or server.auth_type != "oauth":
            raise McpServiceError(f"MCP server '{server.name}' is not an available OAuth server")
        credential = await cls.get_runtime_credential(
            server_id=server_id, credential_scope="user", user_id=user_id, session=session
        )
        if credential is None or credential.oauth_grant_id != credential_grant_id or credential.updated_at is None:
            raise McpServiceError("OAuth credential changed before its user tool discovery began")
        discovery = await cls.discover_url(server.endpoint_url, headers=headers)

        async def persist(write_session: AsyncSession) -> None:
            await cls.merge_user_discovery_into_catalog(
                server.id,
                discovery=discovery,
                session=write_session,
                expected_server=server,
            )
            await cls.replace_user_tool_access(
                server_id=server.id,
                user_id=user_id,
                credential_grant_id=credential_grant_id,
                discovery=discovery,
                session=write_session,
                expected_credential_updated_at=credential.updated_at,
            )

        async with _mcp_session(session, write=True) as db_session:
            await persist(db_session)
        return discovery

    _client = StreamableHttpMcpClient()

    @staticmethod
    async def create_server(
        *,
        name: str,
        display_name: str,
        endpoint_url: str,
        description: str | None = None,
        icon: str | None = None,
        auth_type: str = "none",
        trust_read_only_hints: bool = False,
        tenant_context_header: str | None = None,
        oauth_issuer: str | None = None,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_scopes: str | None = None,
        oauth_resource: str | None = None,
        session: AsyncSession | None = None,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> McpServerRecord:
        try:
            resolved_auth_type = _validate_auth_type(auth_type)
            oauth_issuer = None if oauth_issuer is None else validate_https_url(oauth_issuer, field_name="oauth_issuer")
            oauth_scopes = None if oauth_scopes is None else validate_oauth_scopes_string(oauth_scopes)
            server = McpServerRecord(
                id=str(uuid.uuid4()),
                name=name,
                display_name=display_name,
                description=description,
                icon=icon,
                endpoint_url=endpoint_url,
                available=True,
                auth_type=resolved_auth_type,
                trust_read_only_hints=trust_read_only_hints,
                tenant_context_header=tenant_context_header,
                oauth_issuer=oauth_issuer,
                oauth_client_id=oauth_client_id,
                oauth_scopes=oauth_scopes,
                oauth_resource=oauth_resource,
                has_oauth_client_secret=oauth_client_secret is not None,
            )
        except (TypeError, ValueError) as exc:
            raise McpServiceError(str(exc)) from exc

        try:
            oauth_client_secret_encrypted = encrypt_mcp_server_secret(oauth_client_secret)
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc

        async def insert(write_session: AsyncSession) -> McpServerRecord:
            inserted = await write_session.execute(
                sa.text("""
                    INSERT INTO mcp_servers (
                        id, name, display_name, description, icon, endpoint_url, available, auth_type,
                        trust_read_only_hints, tenant_context_header,
                        oauth_issuer, oauth_client_id, oauth_client_secret_encrypted, oauth_scopes, oauth_resource,
                        created_at, updated_at
                    )
                    VALUES (
                        :id, :name, :display_name, :description, :icon, :endpoint_url, :available, :auth_type,
                        :trust_read_only_hints, :tenant_context_header,
                        :oauth_issuer, :oauth_client_id, :oauth_client_secret_encrypted, :oauth_scopes, :oauth_resource,
                        :created_at, :updated_at
                    )
                    RETURNING *
                """),
                {
                    "id": server.id,
                    "name": server.name,
                    "display_name": server.display_name,
                    "description": server.description,
                    "icon": server.icon,
                    "endpoint_url": server.endpoint_url,
                    "available": server.available,
                    "auth_type": server.auth_type,
                    "trust_read_only_hints": server.trust_read_only_hints,
                    "tenant_context_header": server.tenant_context_header,
                    "oauth_issuer": server.oauth_issuer,
                    "oauth_client_id": server.oauth_client_id,
                    "oauth_client_secret_encrypted": oauth_client_secret_encrypted,
                    "oauth_scopes": server.oauth_scopes,
                    "oauth_resource": server.oauth_resource,
                    "created_at": utc_now_naive(),
                    "updated_at": utc_now_naive(),
                },
            )
            created = _row_to_server(inserted.fetchone())
            if audit_principal is not None:
                await record_catalog_mutation(
                    write_session,
                    audit_principal,
                    action="mcp_server.create",
                    kind="mcp_server",
                    resource_id=created.id,
                    before=None,
                    after=asdict(created),
                )
            return created

        async with _mcp_session(session, write=True) as db_session:
            return await insert(db_session)

    @staticmethod
    async def get_server(
        server_id: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> McpServerRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def fetch(read_session: AsyncSession) -> McpServerRecord | None:
            result = await read_session.execute(
                sa.text(
                    "SELECT * FROM mcp_servers WHERE id = :server_id FOR UPDATE"
                    if for_update
                    else "SELECT * FROM mcp_servers WHERE id = :server_id"
                ),
                {"server_id": server_uuid},
            )
            row = result.fetchone()
            return _row_to_server(row) if row else None

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def get_server_oauth_client_secret(server_id: str, *, session: AsyncSession | None = None) -> str | None:
        """Decrypt and return a server's stored OAuth client secret.

        Returns ``None`` when the server is absent or has no stored secret. The
        plaintext is for in-flight OAuth client authentication only and must
        never be logged or persisted.
        """
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def fetch(read_session: AsyncSession) -> str | None:
            result = await read_session.execute(
                sa.text("SELECT oauth_client_secret_encrypted FROM mcp_servers WHERE id = :server_id"),
                {"server_id": server_uuid},
            )
            row = result.fetchone()
            if row is None:
                return None
            encrypted = row.oauth_client_secret_encrypted
            if encrypted is None:
                return None
            try:
                return decrypt_mcp_server_secret(encrypted)
            except ValueError as exc:
                raise McpServiceError(str(exc)) from exc

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def list_servers(*, session: AsyncSession | None = None) -> list[McpServerRecord]:
        async def fetch(read_session: AsyncSession) -> list[McpServerRecord]:
            result = await read_session.execute(sa.text("SELECT * FROM mcp_servers ORDER BY created_at DESC"))
            return [_row_to_server(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def list_server_summaries(
        *,
        server_id: str | None = None,
        name: str | None = None,
        include_unavailable: bool,
        session: AsyncSession | None = None,
    ) -> list[McpServerSummaryRecord]:
        """Project response metadata without loading cached tool schemas."""
        predicates: list[str] = []
        params: dict[str, Any] = {}
        if server_id is not None:
            predicates.append("id = :server_id")
            params["server_id"] = _require_uuid(server_id, field_name="server_id")
        if name is not None:
            predicates.append("name = :name")
            params["name"] = name
        if not include_unavailable:
            predicates.append("available")
        where = f"WHERE {' AND '.join(predicates)} " if predicates else ""

        async def fetch(read_session: AsyncSession) -> list[McpServerSummaryRecord]:
            result = await read_session.execute(
                sa.text(
                    "SELECT id::text AS id, name, display_name, description, endpoint_url, available, auth_type, "  # noqa: S608  # QRY-5: `where` joins literal id/name/available predicates; values bind as :server_id/:name
                    "trust_read_only_hints, "
                    "tenant_context_header, icon, "
                    "oauth_issuer, oauth_client_id, oauth_scopes, oauth_resource, catalog_id, directory_topic, "
                    "oauth_client_secret_encrypted IS NOT NULL AS has_oauth_client_secret, "
                    "catalog_digest, last_discovered_at, "
                    "CASE WHEN jsonb_typeof(last_catalog->'tools') = 'array' "
                    "THEN jsonb_array_length(last_catalog->'tools') ELSE 0 END AS catalog_tool_count "
                    f"FROM mcp_servers {where}ORDER BY created_at DESC"
                ),
                params,
            )
            rows = result.mappings().all()
            return [McpServerSummaryRecord(**row) for row in rows]

        async with _mcp_session(session) as read_session:
            return await fetch(read_session)

    @staticmethod
    async def list_server_display_names(*, session: AsyncSession | None = None) -> dict[str, str]:
        """Tool catalog enrichment needs only server identities and labels."""
        async with _mcp_session(session) as scoped_session:
            result = await scoped_session.execute(sa.text("SELECT id::text AS id, display_name FROM mcp_servers"))
            rows = result.mappings().all()
        return {row["id"]: row["display_name"] for row in rows}

    @staticmethod
    async def update_server(
        server_id: str,
        *,
        display_name: Any = _UNSET,
        description: Any = _UNSET,
        icon: Any = _UNSET,
        endpoint_url: Any = _UNSET,
        auth_type: Any = _UNSET,
        trust_read_only_hints: Any = _UNSET,
        tenant_context_header: Any = _UNSET,
        oauth_issuer: Any = _UNSET,
        oauth_client_id: Any = _UNSET,
        oauth_client_secret: Any = _UNSET,
        oauth_scopes: Any = _UNSET,
        oauth_resource: Any = _UNSET,
        available: Any = _UNSET,
        session: AsyncSession | None = None,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> McpServerRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def update(write_session: AsyncSession) -> McpServerRecord | None:
            current = await McpService.get_server(server_uuid, session=write_session, for_update=True)
            if current is None:
                return None

            try:
                next_auth_type = current.auth_type if auth_type is _UNSET else auth_type
                resolved_auth_type = _validate_auth_type(next_auth_type)
                next_endpoint_url = current.endpoint_url if endpoint_url is _UNSET else endpoint_url
                next_oauth_issuer = current.oauth_issuer if oauth_issuer is _UNSET else oauth_issuer
                if next_oauth_issuer is not None:
                    next_oauth_issuer = validate_https_url(next_oauth_issuer, field_name="oauth_issuer")
                next_oauth_client_id = current.oauth_client_id if oauth_client_id is _UNSET else oauth_client_id
                next_oauth_scopes = current.oauth_scopes if oauth_scopes is _UNSET else oauth_scopes
                next_oauth_resource = current.oauth_resource if oauth_resource is _UNSET else oauth_resource
                if resolved_auth_type != "oauth":
                    next_oauth_issuer = None
                    next_oauth_client_id = None
                    next_oauth_scopes = None
                    if oauth_resource is _UNSET:
                        next_oauth_resource = None
                if next_oauth_scopes is not None:
                    next_oauth_scopes = validate_oauth_scopes_string(next_oauth_scopes)
                secret_provided = oauth_client_secret is not _UNSET
                next_has_secret = (
                    oauth_client_secret is not None if secret_provided else current.has_oauth_client_secret
                )
                if next_oauth_issuer is None:
                    next_has_secret = False
                client_identity_changed = (
                    next_oauth_issuer != current.oauth_issuer or next_oauth_client_id != current.oauth_client_id
                )
                if (
                    current.has_oauth_client_secret
                    and next_oauth_issuer is not None
                    and client_identity_changed
                    and not secret_provided
                ):
                    raise McpServiceError(STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT)
                next_server = McpServerRecord(
                    id=current.id,
                    name=current.name,
                    display_name=current.display_name if display_name is _UNSET else display_name,
                    description=current.description if description is _UNSET else description,
                    icon=current.icon if icon is _UNSET else icon,
                    endpoint_url=next_endpoint_url,
                    available=current.available if available is _UNSET else available,
                    auth_type=resolved_auth_type,
                    trust_read_only_hints=(
                        current.trust_read_only_hints if trust_read_only_hints is _UNSET else trust_read_only_hints
                    ),
                    tenant_context_header=(
                        current.tenant_context_header if tenant_context_header is _UNSET else tenant_context_header
                    ),
                    oauth_issuer=next_oauth_issuer,
                    oauth_client_id=next_oauth_client_id,
                    oauth_scopes=next_oauth_scopes,
                    oauth_resource=next_oauth_resource,
                    has_oauth_client_secret=next_has_secret,
                    last_catalog=current.last_catalog,
                    catalog_id=current.catalog_id,
                    directory_topic=current.directory_topic,
                    catalog_digest=current.catalog_digest,
                    last_discovered_at=current.last_discovered_at,
                )
                # Resolve the at-rest secret ciphertext mutation:
                #   - issuer cleared -> drop the stored secret;
                #   - secret explicitly provided -> re-encrypt (or clear when None);
                #   - otherwise leave the stored ciphertext untouched.
                if next_oauth_issuer is None:
                    secret_ciphertext: Any = None
                    rewrite_secret = True
                elif secret_provided:
                    secret_ciphertext = encrypt_mcp_server_secret(oauth_client_secret)
                    rewrite_secret = True
                else:
                    secret_ciphertext = None
                    rewrite_secret = False
            except (TypeError, ValueError) as exc:
                raise McpServiceError(str(exc)) from exc
            endpoint_changed = next_server.endpoint_url != current.endpoint_url
            invalidates_imported_tools = _server_update_invalidates_imported_tools(current, next_server)
            oauth_client_changed = _oauth_client_setup_changed(
                current, next_server, oauth_client_secret=oauth_client_secret
            )

            await write_session.execute(
                sa.text("""
                    UPDATE mcp_servers
                    SET display_name = :display_name,
                        description = :description,
                        icon = :icon,
                        endpoint_url = :endpoint_url,
                        available = :available,
                        auth_type = :auth_type,
                        trust_read_only_hints = :trust_read_only_hints,
                        tenant_context_header = :tenant_context_header,
                        oauth_issuer = :oauth_issuer,
                        oauth_client_id = :oauth_client_id,
                        oauth_scopes = :oauth_scopes,
                        oauth_resource = :oauth_resource,
                        oauth_client_secret_encrypted = CASE
                            WHEN :rewrite_secret THEN :oauth_client_secret_encrypted
                            ELSE oauth_client_secret_encrypted
                        END,
                        last_catalog = CASE WHEN :endpoint_changed THEN NULL ELSE last_catalog END,
                        catalog_digest = CASE WHEN :endpoint_changed THEN NULL ELSE catalog_digest END,
                        last_discovered_at = CASE WHEN :endpoint_changed THEN NULL ELSE last_discovered_at END,
                        updated_at = :updated_at
                    WHERE id = :server_id
                """),
                {
                    "server_id": server_uuid,
                    "display_name": next_server.display_name,
                    "description": next_server.description,
                    "icon": next_server.icon,
                    "endpoint_url": next_server.endpoint_url,
                    "available": next_server.available,
                    "auth_type": next_server.auth_type,
                    "trust_read_only_hints": next_server.trust_read_only_hints,
                    "tenant_context_header": next_server.tenant_context_header,
                    "oauth_issuer": next_server.oauth_issuer,
                    "oauth_client_id": next_server.oauth_client_id,
                    "oauth_scopes": next_server.oauth_scopes,
                    "oauth_resource": next_server.oauth_resource,
                    "rewrite_secret": rewrite_secret,
                    "oauth_client_secret_encrypted": secret_ciphertext,
                    "endpoint_changed": endpoint_changed,
                    "updated_at": utc_now_naive(),
                },
            )
            if next_server.auth_type != current.auth_type:
                await write_session.execute(
                    sa.text("""
                        UPDATE mcp_credentials
                        SET status = 'disabled', updated_at = :updated_at
                        WHERE server_id = :server_id
                          AND status <> 'disabled'
                          AND (
                              auth_type <> :auth_type
                              OR (:auth_type = 'oauth' AND credential_scope <> 'user')
                              OR (:auth_type = 'static_headers' AND credential_scope <> 'tenant')
                              OR :auth_type = 'none'
                          )
                    """),
                    {
                        "server_id": server_uuid,
                        "auth_type": next_server.auth_type,
                        "updated_at": utc_now_naive(),
                    },
                )
            if (
                current.auth_type == next_server.auth_type == "oauth"
                and current.oauth_resource_indicator != next_server.oauth_resource_indicator
            ):
                await write_session.execute(
                    sa.text("""
                        UPDATE mcp_credentials
                        SET status = 'needs_reauth', updated_at = :updated_at
                        WHERE server_id = :server_id
                          AND auth_type = 'oauth' AND status IN ('active', 'pending_projection')
                    """),
                    {"server_id": server_uuid, "updated_at": utc_now_naive()},
                )
            if oauth_client_changed:
                await _require_reconnect_after_oauth_client_change(server_uuid, session=write_session)
            if invalidates_imported_tools:
                await McpService.mark_imported_tools_catalog_status(
                    server_uuid,
                    catalog_status="needs_review",
                    session=write_session,
                )
            updated = await McpService.get_server(server_uuid, session=write_session)
            if updated is None:
                raise RuntimeError("Updated MCP server disappeared while its row lock was held")
            if audit_principal is not None:
                await record_catalog_mutation(
                    write_session,
                    audit_principal,
                    action="mcp_server.update",
                    kind="mcp_server",
                    resource_id=server_uuid,
                    before=asdict(current),
                    after=asdict(updated),
                )
            return updated

        async with _mcp_session(session, write=True) as db_session:
            return await update(db_session)

    @staticmethod
    async def delete_server(
        server_id: str,
        *,
        session: AsyncSession | None = None,
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> int | None:
        """Delete an MCP server and imported tools that depend on it."""
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def delete(write_session: AsyncSession) -> int | None:
            await write_session.execute(
                sa.text("SELECT id FROM mcp_servers WHERE id = :server_id FOR UPDATE"),
                {"server_id": server_uuid},
            )
            server = await McpService.get_server(server_uuid, session=write_session)
            if server is None:
                return None
            imported_tools = await McpService.list_imported_tools(
                server_uuid,
                include_deleted=True,
                session=write_session,
            )
            if any(not is_tool_exposed_in_catalog(tool.name) for tool in imported_tools):
                raise McpServiceError(f"MCP server '{server_id}' was not found")
            await acquire_locks(
                write_session,
                [tool_lock_key(tool.name) for tool in imported_tools],
            )
            for tool in imported_tools:
                await write_session.execute(
                    sa.text("""
                        DELETE FROM agent_tools
                        WHERE tool_id = CAST(:tool_id AS uuid)
                    """),
                    {"tool_id": tool.id},
                )
                await write_session.execute(
                    sa.text("""
                        DELETE FROM tools
                        WHERE id = :tool_id
                    """),
                    {"tool_id": tool.id},
                )
            await write_session.execute(
                sa.text("DELETE FROM mcp_credentials WHERE server_id = :server_id"),
                {"server_id": server_uuid},
            )
            await write_session.execute(
                sa.text("DELETE FROM mcp_servers WHERE id = :server_id"),
                {"server_id": server_uuid},
            )
            if audit_principal is not None:
                await record_catalog_mutation(
                    write_session,
                    audit_principal,
                    action="mcp_server.delete",
                    kind="mcp_server",
                    resource_id=server_uuid,
                    before=asdict(server),
                    after=None,
                )
            return len(imported_tools)

        async with _mcp_session(session, write=True) as db_session:
            return await delete(db_session)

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
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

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
    async def upsert_credential(
        *,
        server_id: str,
        credential_scope: str,
        user_id: str | None,
        auth_type: str,
        payload: dict[str, Any] | None,
        background_safe: bool = False,
        refreshable: bool = False,
        oauth_grant_id: str | None = None,
        status: str = "active",
        session: AsyncSession | None = None,
    ) -> McpCredentialRecord:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        if not isinstance(credential_scope, str) or credential_scope not in CREDENTIAL_SCOPES:
            raise McpServiceError("credential_scope must be tenant or user")
        if credential_scope == "tenant" and user_id is not None:
            raise McpServiceError("Tenant MCP credentials must not include user_id")
        if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("User MCP credentials require a non-empty unpadded user_id")
        if not isinstance(auth_type, str) or auth_type not in AUTH_TYPES:
            raise McpServiceError("auth_type is not supported")
        server = await McpService.get_server(server_uuid, session=session)
        if server is None:
            raise McpServiceError(f"MCP server '{server_id}' was not found")
        legacy_static_transition = (
            server.auth_type == "none" and auth_type == "static_headers" and credential_scope == "tenant"
        )
        required_scope = "tenant" if legacy_static_transition else credential_scope_for_auth_type(server.auth_type)
        if required_scope is None:
            raise McpServiceError("MCP servers with auth_type 'none' do not store credentials")
        if (not legacy_static_transition and auth_type != server.auth_type) or credential_scope != required_scope:
            raise McpServiceError(
                f"MCP server auth_type {server.auth_type!r} requires a {required_scope}-scoped "
                f"{server.auth_type} credential"
            )
        if server.auth_type == "oauth" and background_safe:
            raise McpServiceError("User-owned MCP OAuth credentials are interactive-only")
        if status not in {"active", "pending_projection"}:
            raise McpServiceError("MCP credential upsert only supports active or pending_projection credentials")
        if status == "pending_projection" and auth_type != "oauth":
            raise McpServiceError("Only OAuth credentials may await a user tool projection")
        if not isinstance(background_safe, bool):
            raise McpServiceError("background_safe must be a boolean")
        if not isinstance(refreshable, bool):
            raise McpServiceError("refreshable must be a boolean")
        if auth_type == "oauth":
            resolved_oauth_grant_id = _require_uuid(oauth_grant_id or str(uuid.uuid4()), field_name="oauth_grant_id")
        elif oauth_grant_id is not None:
            raise McpServiceError("Only OAuth credentials may include oauth_grant_id")
        else:
            resolved_oauth_grant_id = None
        validate_mcp_credential_payload(
            auth_type=cast(Any, auth_type),
            payload=payload,
        )
        encrypted_payload = encrypt_mcp_credential_payload(payload) if auth_type != "none" else None
        token_expires_at = _oauth_token_expires_at(auth_type=auth_type, payload=payload)
        credential_id = str(uuid.uuid4())

        async def write(write_session: AsyncSession) -> McpCredentialRecord:
            if status == "pending_projection":
                current = await McpService.get_server(server_uuid, session=write_session, for_update=True)
                if (
                    current is None
                    or current.auth_type != "oauth"
                    or payload is None
                    or payload.get("resource") != current.oauth_resource_indicator
                ):
                    raise McpServiceError("MCP OAuth resource changed during sign-in; reconnect to continue")
            if legacy_static_transition:
                transition = await write_session.execute(
                    sa.text("""
                        UPDATE mcp_servers AS server
                        SET auth_type = 'static_headers',
                            updated_at = :updated_at
                        WHERE server.id = :server_id
                          AND server.auth_type = 'none'
                          AND NOT EXISTS (
                              SELECT 1 FROM mcp_credentials AS credential
                              WHERE credential.server_id = server.id
                          )
                        RETURNING server.id
                    """),
                    {"server_id": server_uuid, "updated_at": utc_now_naive()},
                )
                if transition.scalar_one_or_none() is None:
                    raise McpServiceError(
                        "MCP server auth method changed; reload the server before storing credentials"
                    )
            result = await write_session.execute(
                sa.text("""
                    INSERT INTO mcp_credentials (
                        id, server_id, credential_scope, user_id, auth_type, encrypted_payload,
                        status, background_safe, refreshable, token_expires_at, oauth_grant_id,
                        created_at, updated_at
                    )
                    VALUES (
                        :id, :server_id, :credential_scope, :user_id, :auth_type, CAST(:encrypted_payload AS jsonb),
                        :status, :background_safe, :refreshable, :token_expires_at,
                        CAST(:oauth_grant_id AS uuid), :created_at, :updated_at
                    )
                    ON CONFLICT (server_id, credential_scope, (COALESCE(user_id, ''))) DO UPDATE SET
                        auth_type = EXCLUDED.auth_type,
                        encrypted_payload = EXCLUDED.encrypted_payload,
                        status = EXCLUDED.status,
                        background_safe = EXCLUDED.background_safe,
                        refreshable = EXCLUDED.refreshable,
                        token_expires_at = EXCLUDED.token_expires_at,
                        oauth_grant_id = EXCLUDED.oauth_grant_id,
                        updated_at = EXCLUDED.updated_at
                    RETURNING *
                """),
                {
                    "id": credential_id,
                    "server_id": server_uuid,
                    "credential_scope": credential_scope,
                    "user_id": user_id,
                    "auth_type": auth_type,
                    "encrypted_payload": json.dumps(encrypted_payload) if encrypted_payload is not None else None,
                    "status": status,
                    "background_safe": background_safe,
                    "refreshable": refreshable,
                    "token_expires_at": token_expires_at,
                    "oauth_grant_id": resolved_oauth_grant_id,
                    "created_at": utc_now_naive(),
                    "updated_at": utc_now_naive(),
                },
            )
            return _row_to_credential(result.fetchone())

        async with _mcp_session(session, write=True) as db_session:
            return await write(db_session)

    @staticmethod
    async def list_credentials(
        *,
        server_id: str,
        user_id: str | None,
        include_all_user_credentials: bool = False,
        session: AsyncSession | None = None,
    ) -> list[McpCredentialRecord]:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        if user_id is not None and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("user_id must be a non-empty unpadded string")
        if not isinstance(include_all_user_credentials, bool):
            raise McpServiceError("include_all_user_credentials must be a boolean")

        async def fetch(read_session: AsyncSession) -> list[McpCredentialRecord]:
            if include_all_user_credentials:
                result = await read_session.execute(
                    sa.text("""
                        SELECT *
                        FROM mcp_credentials
                        WHERE server_id = :server_id
                        ORDER BY credential_scope ASC, created_at DESC
                    """),
                    {"server_id": server_uuid},
                )
                return [_row_to_credential(row) for row in result.fetchall()]
            result = await read_session.execute(
                sa.text("""
                    SELECT *
                    FROM mcp_credentials
                    WHERE server_id = :server_id
                      AND (
                        credential_scope = 'tenant'
                        OR (credential_scope = 'user' AND user_id = CAST(:user_id AS text))
                      )
                    ORDER BY credential_scope ASC, created_at DESC
                """),
                {"server_id": server_uuid, "user_id": user_id},
            )
            return [_row_to_credential(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def list_visible_credential_summaries_by_server(
        *,
        server_ids: list[str],
        user_id: str | None,
        derive_expired_status: bool = True,
        session: AsyncSession | None = None,
    ) -> dict[str, list[McpCredentialSummaryRecord]]:
        """Visible credentials per server; ``derive_expired_status=False`` returns the stored status verbatim."""
        server_uuids = [_require_uuid(server_id, field_name="server_ids") for server_id in server_ids]
        if user_id is not None and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("user_id must be a non-empty unpadded string")
        grouped: dict[str, list[McpCredentialSummaryRecord]] = {server_id: [] for server_id in server_uuids}
        if not server_uuids:
            return grouped
        params: dict[str, Any] = {"server_ids": server_uuids, "user_id": user_id}
        if derive_expired_status:
            status_projection = (
                "CASE WHEN auth_type = 'oauth' AND status = 'active' "
                "AND refreshable IS FALSE AND token_expires_at <= :now "
                "THEN 'needs_reauth' ELSE status END AS status"
            )
            params["now"] = utc_now_naive()
        else:
            status_projection = "status"

        async def fetch(read_session: AsyncSession) -> dict[str, list[McpCredentialSummaryRecord]]:
            result = await read_session.execute(
                sa.text(f"""
                    SELECT server_id, credential_scope, user_id, auth_type,
                           {status_projection},
                           background_safe, refreshable
                    FROM mcp_credentials
                    WHERE server_id = ANY(CAST(:server_ids AS uuid[]))
                      AND (
                        credential_scope = 'tenant'
                        OR (credential_scope = 'user' AND user_id = CAST(:user_id AS text))
                      )
                    ORDER BY server_id ASC, credential_scope ASC, created_at DESC
                """),  # noqa: S608  # QRY-5: `status_projection` is one of two literal projections chosen by `derive_expired_status`
                params,
            )
            summaries = {server_id: [] for server_id in server_uuids}
            for row in result.fetchall():
                summary = _row_to_credential_summary(row)
                summaries[summary.server_id].append(summary)
            return summaries

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def get_credential(
        *,
        server_id: str,
        credential_id: str,
        user_id: str | None,
        include_all_user_credentials: bool = False,
        session: AsyncSession | None = None,
    ) -> McpCredentialRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")
        if user_id is not None and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("user_id must be a non-empty unpadded string")
        if not isinstance(include_all_user_credentials, bool):
            raise McpServiceError("include_all_user_credentials must be a boolean")

        async def fetch(read_session: AsyncSession) -> McpCredentialRecord | None:
            if include_all_user_credentials:
                result = await read_session.execute(
                    sa.text("""
                        SELECT *
                        FROM mcp_credentials
                        WHERE server_id = :server_id
                          AND id = :credential_id
                    """),
                    {"server_id": server_uuid, "credential_id": credential_uuid},
                )
            else:
                result = await read_session.execute(
                    sa.text("""
                        SELECT *
                        FROM mcp_credentials
                        WHERE server_id = :server_id
                          AND id = :credential_id
                          AND (
                            credential_scope = 'tenant'
                            OR (credential_scope = 'user' AND user_id = CAST(:user_id AS text))
                          )
                    """),
                    {"server_id": server_uuid, "credential_id": credential_uuid, "user_id": user_id},
                )
            row = result.fetchone()
            return _row_to_credential(row) if row else None

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def update_credential(
        *,
        server_id: str,
        credential_id: str,
        auth_type: str,
        payload: dict[str, Any] | None,
        status: str,
        background_safe: bool | None = None,
        refreshable: bool | None = None,
        expected_oauth_grant_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> McpCredentialRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")
        if not isinstance(auth_type, str) or auth_type not in AUTH_TYPES:
            raise McpServiceError("auth_type is not supported")
        if status not in {"active", "disabled", "pending_projection"}:
            raise McpServiceError("MCP credential status must be active, disabled or pending_projection")
        if background_safe is not None and not isinstance(background_safe, bool):
            raise McpServiceError("background_safe must be a boolean")
        if refreshable is not None and not isinstance(refreshable, bool):
            raise McpServiceError("refreshable must be a boolean")
        if expected_oauth_grant_id is not None:
            expected_oauth_grant_id = _require_uuid(expected_oauth_grant_id, field_name="expected_oauth_grant_id")
            if auth_type != "oauth":
                raise McpServiceError("Only OAuth credential updates may require a grant identity")
        validate_mcp_credential_payload(auth_type=cast(Any, auth_type), payload=payload)
        encrypted_payload = encrypt_mcp_credential_payload(payload) if auth_type != "none" else None
        token_expires_at = _oauth_token_expires_at(auth_type=auth_type, payload=payload)

        async def write(write_session: AsyncSession) -> McpCredentialRecord | None:
            current = await McpService.get_credential(
                server_id=server_uuid,
                credential_id=credential_uuid,
                user_id=None,
                include_all_user_credentials=True,
                session=write_session,
            )
            if current is None:
                return None
            server = await McpService.get_server(server_uuid, session=write_session)
            if server is None:
                return None
            required_scope = credential_scope_for_auth_type(server.auth_type)
            if required_scope is None or auth_type != server.auth_type or current.credential_scope != required_scope:
                raise McpServiceError("MCP credential must match the server auth method and owner scope")
            if server.auth_type == "oauth" and background_safe is True:
                raise McpServiceError("User-owned MCP OAuth credentials are interactive-only")
            result = await write_session.execute(
                sa.text("""
                    UPDATE mcp_credentials
                    SET auth_type = :auth_type,
                        encrypted_payload = CAST(:encrypted_payload AS jsonb),
                        status = :status,
                        background_safe = :background_safe,
                        refreshable = :refreshable,
                        token_expires_at = :token_expires_at,
                        updated_at = :updated_at
                    WHERE server_id = :server_id
                      AND id = :credential_id
                      AND (
                        CAST(:expected_oauth_grant_id AS uuid) IS NULL
                        OR (
                          oauth_grant_id = CAST(:expected_oauth_grant_id AS uuid)
                          AND status = :status AND status IN ('active', 'pending_projection')
                        )
                      )
                    RETURNING *
                """),
                {
                    "server_id": server_uuid,
                    "credential_id": credential_uuid,
                    "auth_type": auth_type,
                    "encrypted_payload": json.dumps(encrypted_payload) if encrypted_payload is not None else None,
                    "status": status,
                    "background_safe": current.background_safe if background_safe is None else background_safe,
                    "refreshable": current.refreshable if refreshable is None else refreshable,
                    "token_expires_at": token_expires_at,
                    "expected_oauth_grant_id": expected_oauth_grant_id,
                    "updated_at": utc_now_naive(),
                },
            )
            row = result.fetchone()
            return _row_to_credential(row) if row is not None else None

        async with _mcp_session(session, write=True) as db_session:
            return await write(db_session)

    @staticmethod
    async def set_oauth_grant_needs_reauth(
        *,
        server_id: str,
        credential_id: str,
        oauth_grant_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        """Disable only the exact OAuth grant whose projection could not be stored."""
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")
        grant_uuid = _require_uuid(oauth_grant_id, field_name="oauth_grant_id")

        async def write(write_session: AsyncSession) -> bool:
            result = await write_session.execute(
                sa.text("""
                    UPDATE mcp_credentials
                    SET status = 'needs_reauth', updated_at = :updated_at
                    WHERE server_id = :server_id
                      AND id = :credential_id
                      AND auth_type = 'oauth'
                      AND oauth_grant_id = CAST(:oauth_grant_id AS uuid)
                      AND status IN ('active', 'pending_projection')
                    RETURNING id
                """),
                {
                    "server_id": server_uuid,
                    "credential_id": credential_uuid,
                    "oauth_grant_id": grant_uuid,
                    "updated_at": utc_now_naive(),
                },
            )
            return result.scalar_one_or_none() is not None

        async with _mcp_session(session, write=True) as db_session:
            return await write(db_session)

    @staticmethod
    async def activate_oauth_grant(
        *,
        server_id: str,
        credential_id: str,
        oauth_grant_id: str,
        session: AsyncSession,
    ) -> McpCredentialRecord:
        """Promote one projected OAuth grant; a superseded grant cannot be activated."""
        result = await session.execute(
            sa.text("""
                UPDATE mcp_credentials
                SET status = 'active', updated_at = :updated_at
                WHERE server_id = :server_id
                  AND id = :credential_id
                  AND auth_type = 'oauth'
                  AND status = 'pending_projection'
                  AND oauth_grant_id = CAST(:oauth_grant_id AS uuid)
                RETURNING *
            """),
            {
                "server_id": _require_uuid(server_id, field_name="server_id"),
                "credential_id": _require_uuid(credential_id, field_name="credential_id"),
                "oauth_grant_id": _require_uuid(oauth_grant_id, field_name="oauth_grant_id"),
                "updated_at": utc_now_naive(),
            },
        )
        row = result.fetchone()
        if row is None:
            raise McpServiceError("OAuth credential changed before its projection was activated")
        return _row_to_credential(row)

    @staticmethod
    async def list_oauth_credentials_due_for_refresh(
        *,
        within_seconds: int,
        session: AsyncSession | None = None,
    ) -> list[McpCredentialRecord]:
        """Return OAuth grants due for refresh or an expiry-state transition.

        Used by the background refresh worker. Filters to oauth rows that are
        Active refreshable grants use the lead window; nonrefreshable grants
        become candidates only at actual expiry (naive UTC comparison).
        """
        if not isinstance(within_seconds, int) or isinstance(within_seconds, bool) or within_seconds < 0:
            raise McpServiceError("within_seconds must be a non-negative integer")
        threshold = utc_now_naive() + timedelta(seconds=within_seconds)

        async def fetch(read_session: AsyncSession) -> list[McpCredentialRecord]:
            result = await read_session.execute(
                sa.text("""
                    SELECT *
                    FROM mcp_credentials
                    WHERE auth_type = 'oauth'
                      AND status = 'active'
                      AND token_expires_at IS NOT NULL
                      AND ((refreshable IS TRUE AND token_expires_at <= :threshold)
                           OR (refreshable IS FALSE AND token_expires_at <= :now))
                    ORDER BY token_expires_at ASC
                """),
                {"threshold": threshold, "now": utc_now_naive()},
            )
            return [_row_to_credential(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def list_oauth_projection_refresh_candidates(
        *,
        stale_after_seconds: int,
        limit: int,
        user_id: str | None = None,
        server_ids: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> list[McpCredentialRecord]:
        """Return a bounded set of active user grants whose tool projection is stale."""
        if not isinstance(stale_after_seconds, int) or isinstance(stale_after_seconds, bool) or stale_after_seconds < 0:
            raise McpServiceError("stale_after_seconds must be a non-negative integer")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 1000:
            raise McpServiceError("limit must be an integer between 1 and 1000")
        if user_id is not None and (not isinstance(user_id, str) or not user_id or user_id != user_id.strip()):
            raise McpServiceError("user_id must be a non-empty unpadded string")
        resolved_server_ids = None
        if server_ids is not None:
            resolved_server_ids = [_require_uuid(server_id, field_name="server_ids") for server_id in server_ids]
            if not resolved_server_ids:
                return []
        threshold = utc_now_naive() - timedelta(seconds=stale_after_seconds)

        async def fetch(read_session: AsyncSession) -> list[McpCredentialRecord]:
            predicates = [
                "credential.auth_type = 'oauth'",
                "credential.credential_scope = 'user'",
                "credential.status IN ('active', 'pending_projection')",
                "credential.oauth_grant_id IS NOT NULL",
                "server.available",
                "(credential.tool_projection_refreshed_at IS NULL "
                "OR (credential.tool_projection_refresh_after IS NOT NULL "
                "AND credential.tool_projection_refresh_after <= timezone('utc', now())) "
                "OR (credential.tool_projection_refresh_after IS NULL "
                "AND credential.tool_projection_refreshed_at <= :threshold))",
            ]
            params: dict[str, Any] = {"threshold": threshold, "limit": limit}
            if user_id is not None:
                predicates.append("credential.user_id = :user_id")
                params["user_id"] = user_id
            if resolved_server_ids is not None:
                predicates.append("server.id = ANY(CAST(:server_ids AS uuid[]))")
                params["server_ids"] = resolved_server_ids
            result = await read_session.execute(
                sa.text(
                    f"""
                    SELECT credential.*
                    FROM mcp_credentials AS credential
                    JOIN mcp_servers AS server ON server.id = credential.server_id
                    WHERE {" AND ".join(predicates)}
                    ORDER BY credential.tool_projection_refreshed_at ASC NULLS FIRST,
                             credential.updated_at ASC
                    LIMIT :limit
                    """  # noqa: S608  # QRY-5: `predicates` is a fixed list of literal credential filters; the threshold binds as :threshold
                ),
                params,
            )
            return [_row_to_credential(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def list_servers_by_ids(
        server_ids: Iterable[str],
        *,
        session: AsyncSession | None = None,
    ) -> list[McpServerRecord]:
        """Load a bounded server set in one query for projection refresh batches."""
        resolved_ids = sorted({_require_uuid(server_id, field_name="server_ids") for server_id in server_ids})
        if not resolved_ids:
            return []
        if len(resolved_ids) > 1000:
            raise McpServiceError("server_ids cannot contain more than 1000 entries")

        async def fetch(read_session: AsyncSession) -> list[McpServerRecord]:
            result = await read_session.execute(
                sa.text("""
                    SELECT *
                    FROM mcp_servers
                    WHERE id = ANY(CAST(:server_ids AS uuid[]))
                """),
                {"server_ids": resolved_ids},
            )
            return [_row_to_server(row) for row in result.fetchall()]

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @staticmethod
    async def delete_credential(
        *,
        server_id: str,
        credential_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")

        async def delete(write_session: AsyncSession) -> bool:
            result = await write_session.execute(
                sa.text("""
                    WITH deleted_credential AS (
                        DELETE FROM mcp_credentials
                        WHERE server_id = :server_id
                          AND id = :credential_id
                        RETURNING server_id, credential_scope, user_id
                    ), deleted_access AS (
                        DELETE FROM mcp_user_tool_access AS access
                        USING deleted_credential AS credential
                        WHERE credential.credential_scope = 'user'
                          AND access.server_id = credential.server_id
                          AND access.user_id = credential.user_id
                    )
                    SELECT EXISTS (SELECT 1 FROM deleted_credential)
                """),
                {"server_id": server_uuid, "credential_id": credential_uuid},
            )
            return bool(result.scalar_one())

        async with _mcp_session(session, write=True) as db_session:
            return await delete(db_session)

    @staticmethod
    async def list_tenant_runtime_credentials(
        server_ids: Iterable[str], *, session: AsyncSession | None = None
    ) -> dict[str, McpCredentialRecord]:
        """Load tenant credentials once for a bounded worker page, retaining their stored status."""
        ids = list({_require_uuid(value, field_name="server_id") for value in server_ids})
        if not ids:
            return {}
        async with _mcp_session(session) as db_session:
            result = await db_session.execute(
                sa.text(
                    "SELECT * FROM mcp_credentials WHERE server_id = ANY(CAST(:server_ids AS uuid[])) "
                    "AND credential_scope = 'tenant' AND user_id IS NULL"
                ),
                {"server_ids": ids},
            )
            credentials = [_row_to_credential(row) for row in result.fetchall()]
            return {credential.server_id: credential for credential in credentials}

    @staticmethod
    async def get_runtime_credential(
        *,
        server_id: str,
        credential_scope: CredentialScope,
        user_id: str | None,
        session: AsyncSession | None = None,
    ) -> McpCredentialRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        if not isinstance(credential_scope, str) or credential_scope not in CREDENTIAL_SCOPES:
            raise McpServiceError("credential_scope must be tenant or user")
        if credential_scope == "tenant" and user_id is not None:
            raise McpServiceError("Tenant MCP credentials must not include user_id")
        if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("User MCP credentials require a non-empty unpadded user_id")

        async def fetch(read_session: AsyncSession) -> McpCredentialRecord | None:
            result = await read_session.execute(
                sa.text("""
                    SELECT *
                    FROM mcp_credentials
                    WHERE server_id = :server_id
                      AND credential_scope = :credential_scope
                      AND (
                        (CAST(:user_id AS text) IS NULL AND user_id IS NULL)
                        OR user_id = CAST(:user_id AS text)
                      )
                """),
                {"server_id": server_uuid, "credential_scope": credential_scope, "user_id": user_id},
            )
            rows = result.fetchall()
            if len(rows) > 1:
                raise McpServiceError("Multiple MCP credentials matched the runtime credential lookup")
            return _row_to_credential(rows[0]) if rows else None

        async with _mcp_session(session) as db_session:
            return await fetch(db_session)

    @classmethod
    async def discover_url(
        cls,
        endpoint_url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> McpDiscoveryResult:
        return await cls._client.discover(endpoint_url, headers=headers)

    @classmethod
    async def discover_server(
        cls,
        server_id: str,
        *,
        headers: dict[str, str] | None = None,
        session: AsyncSession | None = None,
    ) -> McpDiscoveryResult:
        server = await cls.get_server(server_id, session=session)
        if server is None:
            raise McpServiceError(f"MCP server '{server_id}' was not found")
        if not server.available:
            raise McpServiceError(f"MCP server '{server.name}' is not available")
        discovery = await cls._client.discover(server.endpoint_url, headers=headers)
        await cls.update_server_catalog(server.id, discovery=discovery, session=session, expected_server=server)
        return discovery

    @staticmethod
    async def list_catalog_reviews(server_id: str) -> list[dict[str, Any]]:
        """Return approved and currently observed definitions for administrator review."""
        server = await McpService.get_server(server_id)
        if server is None:
            raise McpServiceError("MCP server was not found")
        catalog = server.last_catalog
        entries = {entry["remote_tool_name"]: entry for entry in catalog["tools"]} if isinstance(catalog, dict) else {}
        reviews = []
        for imported in _index_imported_tools(await McpService.list_imported_tools(server_id)).values():
            if imported.mcp.catalog_status != "needs_review":
                continue
            reviews.append(
                {
                    "tool_id": str(imported.tool.id),
                    "name": imported.tool.name,
                    "approved": {
                        "description": imported.tool.description,
                        "title": imported.mcp.approved_metadata["title"] if imported.mcp.approved_metadata else None,
                        "annotations": imported.mcp.approved_metadata["annotations"]
                        if imported.mcp.approved_metadata
                        else None,
                        "metadata_known": imported.mcp.approved_metadata is not None,
                        "input_schema": imported.mcp.input_schema,
                        "output_schema": imported.mcp.output_schema,
                        "tool_digest": imported.mcp.tool_digest,
                    },
                    "proposed": entries.get(imported.mcp.remote_tool_name),
                }
            )
        return reviews

    @staticmethod
    async def approve_catalog_tool(
        server_id: str, tool_id: str, *, expected_digest: str, audit_principal: AuthenticatedPrincipal
    ) -> None:
        """Approve the exact reviewed remote definition, refusing a superseded review."""
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                sa.text("SELECT id FROM mcp_servers WHERE id = :id FOR UPDATE"),
                {"id": _require_uuid(server_id, field_name="server_id")},
            )
            server = await McpService.get_server(server_id, session=session)
            if server is None:
                raise McpServiceError("MCP server was not found")
            await acquire_locks(
                session,
                [
                    tool_lock_key(tool.name)
                    for tool in await McpService.list_imported_tools(server_id, session=session)
                    if str(tool.id) == tool_id
                ],
            )
            imported = next(
                (
                    item
                    for item in _index_imported_tools(
                        await McpService.list_imported_tools(server_id, session=session)
                    ).values()
                    if str(item.tool.id) == tool_id
                ),
                None,
            )
            if imported is None:
                raise McpServiceError("Imported MCP tool was not found")
            catalog = server.last_catalog
            entry = (
                next(
                    (entry for entry in catalog["tools"] if entry["remote_tool_name"] == imported.mcp.remote_tool_name),
                    None,
                )
                if isinstance(catalog, dict)
                else None
            )
            if entry is None or entry["tool_digest"] != expected_digest:
                raise McpServiceError("MCP definition changed since review; reload the proposed definition")
            discovered = _discovered_tool_from_catalog(entry)
            schema = _validated_catalog_tools(server_id, [discovered])[discovered.remote_tool_name]
            configuration = imported.configuration_with_catalog_metadata(
                "active", title=discovered.title, discovered_schema=schema
            )
            await _bulk_update_imported_tool_configurations(
                session, [{"tool_id": tool_id, "configuration": configuration}]
            )
            await session.execute(
                sa.text("UPDATE tools SET description = :description WHERE id = :id"),
                {"description": discovered.description, "id": tool_id},
            )
            await record_catalog_mutation(
                session,
                audit_principal,
                action="mcp_tool.catalog_approve",
                kind="tool",
                resource_id=tool_id,
                before={
                    "name": imported.tool.name,
                    "configuration": imported.configuration,
                    "description": imported.tool.description,
                },
                after={
                    "name": imported.tool.name,
                    "configuration": configuration,
                    "description": discovered.description,
                },
            )
            await session.commit()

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
                    f"SELECT last_catalog, {', '.join(_DISCOVERY_CONFIGURATION_COLUMNS)} "  # noqa: S608  # QRY-5: `_DISCOVERY_CONFIGURATION_COLUMNS` is a module-level column tuple
                    "FROM mcp_servers WHERE id = :server_id FOR UPDATE"
                ),
                {"server_id": server_uuid},
            )
            current_row = current.fetchone()
            _require_current_discovery_server(expected_server, current_row)
            assert current_row is not None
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
                    "last_catalog": json.dumps(payload),
                    "catalog_digest": discovery.catalog_digest,
                    "last_discovered_at": utc_now_naive(),
                    "updated_at": utc_now_naive(),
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
                    f"SELECT last_catalog, {', '.join(_DISCOVERY_CONFIGURATION_COLUMNS)} "  # noqa: S608  # QRY-5: `_DISCOVERY_CONFIGURATION_COLUMNS` is a module-level column tuple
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
            now = utc_now_naive()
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

    @classmethod
    async def import_tool(
        cls,
        *,
        server_id: str,
        remote_tool_name: str,
        created_by_user_id: str,
        catalog_status: CatalogStatus = "active",
        session: AsyncSession | None = None,
        available: bool = False,
    ) -> ToolData:
        try:
            remote_tool_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc
        if catalog_status not in CATALOG_STATUSES:
            raise McpServiceError("catalog_status is not supported")
        [tool] = await cls._import_catalog_selection(
            server_id=server_id,
            created_by_user_id=created_by_user_id,
            session=session,
            remote_tool_name=remote_tool_name,
            catalog_status=catalog_status,
            available=available,
        )
        return tool

    @classmethod
    async def import_catalog_tools(
        cls,
        *,
        server: McpServerRecord,
        created_by_user_id: str,
    ) -> list[str]:
        """Import the locked stored catalog; existing imported choices are durable."""
        tools = await cls._import_catalog_selection(
            server_id=server.id,
            created_by_user_id=created_by_user_id,
            available=True,
        )
        return [tool.name for tool in tools]

    @classmethod
    async def _import_catalog_selection(
        cls,
        *,
        server_id: str,
        created_by_user_id: str,
        available: bool,
        remote_tool_name: str | None = None,
        catalog_status: CatalogStatus = "active",
        session: AsyncSession | None = None,
    ) -> list[ToolData]:
        async with _mcp_session(session, write=True) as write_session:
            await write_session.execute(
                sa.text("SELECT id FROM mcp_servers WHERE id = :server_id FOR UPDATE"),
                {"server_id": _require_uuid(server_id, field_name="server_id")},
            )
            current = await cls.get_server(server_id, session=write_session)
            if current is None:
                raise McpServiceError(f"MCP server '{server_id}' was not found")
            if not current.available:
                raise McpServiceError(f"MCP server '{current.name}' is not available")
            if remote_tool_name is not None and not is_tool_exposed_in_catalog(
                build_agentflow_tool_name(server_name=current.name, remote_tool_name=remote_tool_name)
            ):
                raise McpServiceError("MCP tool was not found in the server catalog")
            # Discovery has already been persisted by the caller. A refresh may have superseded its
            # supplied snapshot while import waited for the row lock; only the locked catalog is authoritative.
            catalog = current.last_catalog
            if not isinstance(catalog, dict) or not isinstance(catalog.get("tools"), list):
                raise McpServiceError("Discover the MCP server catalog before importing tools")
            discovered = []
            for entry in catalog["tools"]:
                if not isinstance(entry, dict):
                    raise McpServiceError("Stored MCP catalog entries must be objects")
                discovered.append(_discovered_tool_from_catalog(entry))
            _validated_catalog_tools(current.id, discovered)
            if remote_tool_name is not None:
                discovered = [tool for tool in discovered if tool.remote_tool_name == remote_tool_name]
                if not discovered:
                    raise McpServiceError(f"MCP tool '{remote_tool_name}' was not found in the server catalog")
            candidates = []
            for remote in discovered:
                try:
                    name = build_agentflow_tool_name(server_name=current.name, remote_tool_name=remote.remote_tool_name)
                except ValueError as exc:
                    raise McpServiceError(str(exc)) from exc
                if not is_tool_exposed_in_catalog(name):
                    if remote_tool_name is not None:
                        raise McpServiceError("MCP tool was not found in the server catalog")
                    continue
                try:
                    reject_reserved_tool_parameters(name, remote.input_schema)
                except ValueError as exc:
                    if remote_tool_name is not None:
                        raise McpServiceError(
                            f"MCP tool '{remote.remote_tool_name}' cannot be imported: {exc}"
                        ) from exc
                    logger.warning(
                        f"Skipped MCP tool '{remote.remote_tool_name}' on server '{current.name}': {exc}",
                        event="mcp.catalog_tool_reserved_parameter",
                        data={"server_id": current.id, "remote_tool_name": remote.remote_tool_name},
                    )
                    continue
                candidates.append((name, remote))
            pending_agents = []
            if remote_tool_name is None:
                from framework.mcp import server_assignment as assignment  # noqa: PLC0415  # LAYER-1: import cycle

                pending_agents = await assignment.pending_initial_server_agents(write_session, server_id=current.id)
            await acquire_locks(
                write_session,
                [
                    *(agent_lock_key(agent) for agent in pending_agents),
                    *(tool_lock_key(name) for name, _remote in candidates),
                ],
            )
            existing = _index_imported_tools(
                await cls.list_imported_tools(current.id, include_deleted=True, session=write_session)
            )
            if remote_tool_name in existing:
                raise McpToolAlreadyImportedError(f"MCP tool '{remote_tool_name}' is already imported")
            tools = [
                ToolService.build_mcp_tool(
                    user_id=created_by_user_id,
                    name=name,
                    description=remote.description,
                    display_name=remote.title,
                    require_approval=mcp_tool_requires_approval(current, remote.annotations),
                    available=available,
                    mcp_config={
                        "server_id": current.id,
                        "remote_tool_name": remote.remote_tool_name,
                        "input_schema": remote.input_schema,
                        "output_schema": remote.output_schema,
                        "tool_digest": remote.digest,
                        "catalog_status": catalog_status,
                        "approved_metadata": {"title": remote.title, "annotations": remote.annotations},
                    },
                )
                for name, remote in candidates
                if remote.remote_tool_name not in existing
            ]
            await ToolService.insert_mcp_tools_in_session(write_session, tools)
            if remote_tool_name is None:
                from framework.mcp import server_assignment as assignment  # noqa: PLC0415  # LAYER-1: import cycle

                await assignment.complete_initial_server_assignments(
                    write_session,
                    server_id=current.id,
                    agent_ids=pending_agents,
                    tool_names=[name for name, _remote in candidates],
                )
            return tools
