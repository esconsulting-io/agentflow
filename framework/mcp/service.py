"""Tenant-scoped MCP server, credential, discovery, and import service."""

from __future__ import annotations

from datetime import timedelta, timezone
import json
from typing import Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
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
    CREDENTIAL_SCOPE_POLICIES,
    CREDENTIAL_SCOPES,
    CatalogStatus,
    CredentialScope,
    CredentialScopePolicy,
    McpServerRecord,
    build_agentflow_tool_name,
    parse_oauth_expires_at,
    validate_allowed_credential_scopes,
    validate_credential_scope_allowed,
    validate_credential_scope_policy_allowed,
    validate_https_url,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_uuid_string,
)
from framework.security.redaction import redact_text
from framework.services.execution_guard import acquire_locks, tool_lock_key
from framework.services.tool_service import TOOL_INACTIVE_REASON_DELETED, ToolService
from framework.utils.datetime_utils import utc_now_naive


class McpServiceError(ValueError):
    """Raised for MCP management contract violations."""


logger = get_logger()

_UNSET = object()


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
        status=row.status,
        allowed_credential_scopes=tuple(row.allowed_credential_scopes),
        default_credential_scope=row.default_credential_scope,
        tenant_context_header=row.tenant_context_header,
        icon=row.icon,
        oauth_issuer=getattr(row, "oauth_issuer", None),
        oauth_client_id=getattr(row, "oauth_client_id", None),
        oauth_scopes=getattr(row, "oauth_scopes", None),
        has_oauth_client_secret=getattr(row, "oauth_client_secret_encrypted", None) is not None,
        last_catalog=row.last_catalog,
        catalog_digest=row.catalog_digest,
        last_discovered_at=row.last_discovered_at,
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


def _catalog_status_for_imported_tool(
    *,
    latest_tool_digests: dict[str, str],
    remote_tool_name: str,
    imported_tool_digest: str,
) -> CatalogStatus:
    latest_digest = latest_tool_digests.get(remote_tool_name)
    if latest_digest is None:
        return "unavailable"
    if latest_digest != imported_tool_digest:
        return "needs_review"
    return "active"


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
    )


def _server_update_invalidates_imported_tools(current: McpServerRecord, updated: McpServerRecord) -> bool:
    return (
        updated.endpoint_url != current.endpoint_url
        or updated.allowed_credential_scopes != current.allowed_credential_scopes
    )


class McpService:
    """Management service for tenant-local MCP configuration."""

    _client = StreamableHttpMcpClient()

    @staticmethod
    async def create_server(
        *,
        name: str,
        display_name: str,
        endpoint_url: str,
        description: str | None = None,
        icon: str | None = None,
        allowed_credential_scopes: list[str] | tuple[str, ...] = ("tenant",),
        default_credential_scope: str = "tenant",
        tenant_context_header: str | None = None,
        oauth_issuer: str | None = None,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_scopes: str | None = None,
        status: str = "active",
        session: AsyncSession | None = None,
    ) -> McpServerRecord:
        try:
            oauth_issuer = None if oauth_issuer is None else validate_https_url(oauth_issuer, field_name="oauth_issuer")
            oauth_scopes = None if oauth_scopes is None else validate_oauth_scopes_string(oauth_scopes)
            server = McpServerRecord(
                id=str(uuid.uuid4()),
                name=name,
                display_name=display_name,
                description=description,
                icon=icon,
                endpoint_url=endpoint_url,
                status=cast(Any, status),
                allowed_credential_scopes=validate_allowed_credential_scopes(allowed_credential_scopes),
                default_credential_scope=cast(Any, default_credential_scope),
                tenant_context_header=tenant_context_header,
                oauth_issuer=oauth_issuer,
                oauth_client_id=oauth_client_id,
                oauth_scopes=oauth_scopes,
                has_oauth_client_secret=oauth_client_secret is not None,
            )
        except (TypeError, ValueError) as exc:
            raise McpServiceError(str(exc)) from exc

        try:
            oauth_client_secret_encrypted = encrypt_mcp_server_secret(oauth_client_secret)
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc

        async def insert(write_session: AsyncSession) -> None:
            await write_session.execute(
                sa.text("""
                    INSERT INTO mcp_servers (
                        id, name, display_name, description, icon, endpoint_url, status,
                        allowed_credential_scopes, default_credential_scope, tenant_context_header,
                        oauth_issuer, oauth_client_id, oauth_client_secret_encrypted, oauth_scopes,
                        created_at, updated_at
                    )
                    VALUES (
                        :id, :name, :display_name, :description, :icon, :endpoint_url, :status,
                        :allowed_credential_scopes, :default_credential_scope, :tenant_context_header,
                        :oauth_issuer, :oauth_client_id, :oauth_client_secret_encrypted, :oauth_scopes,
                        :created_at, :updated_at
                    )
                """),
                {
                    "id": server.id,
                    "name": server.name,
                    "display_name": server.display_name,
                    "description": server.description,
                    "icon": server.icon,
                    "endpoint_url": server.endpoint_url,
                    "status": server.status,
                    "allowed_credential_scopes": list(server.allowed_credential_scopes),
                    "default_credential_scope": server.default_credential_scope,
                    "tenant_context_header": server.tenant_context_header,
                    "oauth_issuer": server.oauth_issuer,
                    "oauth_client_id": server.oauth_client_id,
                    "oauth_client_secret_encrypted": oauth_client_secret_encrypted,
                    "oauth_scopes": server.oauth_scopes,
                    "created_at": utc_now_naive(),
                    "updated_at": utc_now_naive(),
                },
            )

        if session is not None:
            await insert(session)
            return server
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            await insert(db_session)
            await db_session.commit()
        return server

    @staticmethod
    async def get_server(server_id: str, *, session: AsyncSession | None = None) -> McpServerRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def fetch(read_session: AsyncSession) -> McpServerRecord | None:
            result = await read_session.execute(
                sa.text("SELECT * FROM mcp_servers WHERE id = :server_id"),
                {"server_id": server_uuid},
            )
            row = result.fetchone()
            return _row_to_server(row) if row else None

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

    @staticmethod
    async def list_servers(*, session: AsyncSession | None = None) -> list[McpServerRecord]:
        async def fetch(read_session: AsyncSession) -> list[McpServerRecord]:
            result = await read_session.execute(sa.text("SELECT * FROM mcp_servers ORDER BY created_at DESC"))
            return [_row_to_server(row) for row in result.fetchall()]

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

    @staticmethod
    async def update_server(
        server_id: str,
        *,
        display_name: Any = _UNSET,
        description: Any = _UNSET,
        icon: Any = _UNSET,
        endpoint_url: Any = _UNSET,
        allowed_credential_scopes: Any = _UNSET,
        default_credential_scope: Any = _UNSET,
        tenant_context_header: Any = _UNSET,
        oauth_issuer: Any = _UNSET,
        oauth_client_id: Any = _UNSET,
        oauth_client_secret: Any = _UNSET,
        oauth_scopes: Any = _UNSET,
        status: Any = _UNSET,
        session: AsyncSession | None = None,
    ) -> McpServerRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def update(write_session: AsyncSession) -> McpServerRecord | None:
            current = await McpService.get_server(server_uuid, session=write_session)
            if current is None:
                return None

            try:
                next_endpoint_url = current.endpoint_url if endpoint_url is _UNSET else endpoint_url
                next_allowed_scopes = (
                    current.allowed_credential_scopes
                    if allowed_credential_scopes is _UNSET
                    else validate_allowed_credential_scopes(allowed_credential_scopes)
                )
                next_default_scope = (
                    current.default_credential_scope if default_credential_scope is _UNSET else default_credential_scope
                )
                validate_credential_scope_allowed(
                    credential_scope=cast(CredentialScope, next_default_scope),
                    allowed_credential_scopes=next_allowed_scopes,
                    field_name="default_credential_scope",
                )
                next_oauth_issuer = current.oauth_issuer if oauth_issuer is _UNSET else oauth_issuer
                if next_oauth_issuer is not None:
                    next_oauth_issuer = validate_https_url(next_oauth_issuer, field_name="oauth_issuer")
                next_oauth_client_id = current.oauth_client_id if oauth_client_id is _UNSET else oauth_client_id
                next_oauth_scopes = current.oauth_scopes if oauth_scopes is _UNSET else oauth_scopes
                if next_oauth_scopes is not None:
                    next_oauth_scopes = validate_oauth_scopes_string(next_oauth_scopes)
                secret_provided = oauth_client_secret is not _UNSET
                next_has_secret = (
                    oauth_client_secret is not None if secret_provided else current.has_oauth_client_secret
                )
                if next_oauth_issuer is None:
                    next_has_secret = False
                next_server = McpServerRecord(
                    id=current.id,
                    name=current.name,
                    display_name=current.display_name if display_name is _UNSET else display_name,
                    description=current.description if description is _UNSET else description,
                    icon=current.icon if icon is _UNSET else icon,
                    endpoint_url=next_endpoint_url,
                    status=current.status if status is _UNSET else cast(Any, status),
                    allowed_credential_scopes=next_allowed_scopes,
                    default_credential_scope=cast(Any, next_default_scope),
                    tenant_context_header=(
                        current.tenant_context_header if tenant_context_header is _UNSET else tenant_context_header
                    ),
                    oauth_issuer=next_oauth_issuer,
                    oauth_client_id=next_oauth_client_id,
                    oauth_scopes=next_oauth_scopes,
                    has_oauth_client_secret=next_has_secret,
                    last_catalog=current.last_catalog,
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

            await write_session.execute(
                sa.text("""
                    UPDATE mcp_servers
                    SET display_name = :display_name,
                        description = :description,
                        icon = :icon,
                        endpoint_url = :endpoint_url,
                        status = :status,
                        allowed_credential_scopes = :allowed_credential_scopes,
                        default_credential_scope = :default_credential_scope,
                        tenant_context_header = :tenant_context_header,
                        oauth_issuer = :oauth_issuer,
                        oauth_client_id = :oauth_client_id,
                        oauth_scopes = :oauth_scopes,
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
                    "status": next_server.status,
                    "allowed_credential_scopes": list(next_server.allowed_credential_scopes),
                    "default_credential_scope": next_server.default_credential_scope,
                    "tenant_context_header": next_server.tenant_context_header,
                    "oauth_issuer": next_server.oauth_issuer,
                    "oauth_client_id": next_server.oauth_client_id,
                    "oauth_scopes": next_server.oauth_scopes,
                    "rewrite_secret": rewrite_secret,
                    "oauth_client_secret_encrypted": secret_ciphertext,
                    "endpoint_changed": endpoint_changed,
                    "updated_at": utc_now_naive(),
                },
            )
            if invalidates_imported_tools:
                await McpService.mark_imported_tools_catalog_status(
                    server_uuid,
                    catalog_status="needs_review",
                    session=write_session,
                )
            return await McpService.get_server(server_uuid, session=write_session)

        if session is not None:
            return await update(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            updated = await update(db_session)
            await db_session.commit()
            return updated

    @staticmethod
    async def delete_server(server_id: str, *, session: AsyncSession | None = None) -> int | None:
        """Delete an MCP server and imported tools that depend on it."""
        server_uuid = _require_uuid(server_id, field_name="server_id")

        async def delete(write_session: AsyncSession) -> int | None:
            server = await McpService.get_server(server_uuid, session=write_session)
            if server is None:
                return None
            imported_tools = await McpService.list_imported_tools(
                server_uuid,
                include_deleted=True,
                session=write_session,
            )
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
            return len(imported_tools)

        if session is not None:
            return await delete(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            deleted_tool_count = await delete(db_session)
            await db_session.commit()
            return deleted_tool_count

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
                      AND COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason
                    ORDER BY created_at DESC
                """)
                params["deleted_reason"] = TOOL_INACTIVE_REASON_DELETED

            result = await read_session.execute(statement, params)
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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
                      AND COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason
                    GROUP BY configuration->'mcp'->>'server_id'
                """),
                {
                    "server_ids": server_uuids,
                    "deleted_reason": TOOL_INACTIVE_REASON_DELETED,
                },
            )
            grouped = dict(counts)
            for row in result.fetchall():
                grouped[str(row.server_id)] = int(row.imported_tool_count)
            return grouped

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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
                    SELECT id, name, configuration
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
            for row in catalog_rows:
                configuration = row.configuration
                if not isinstance(configuration, dict):
                    raise McpServiceError(f"Imported MCP tool '{row.id}' has non-object configuration")
                mcp_config = configuration.get("mcp")
                if not isinstance(mcp_config, dict):
                    raise McpServiceError(f"Imported MCP tool '{row.id}' is missing configuration.mcp")
                updated_mcp_config = dict(mcp_config)
                updated_mcp_config["catalog_status"] = catalog_status
                updated_configuration = dict(configuration)
                updated_configuration["mcp"] = updated_mcp_config
                await write_session.execute(
                    sa.text("""
                        UPDATE tools
                        SET configuration = CAST(:configuration AS jsonb),
                            updated_at = :updated_at
                        WHERE id = :tool_id
                    """),
                    {
                        "configuration": json.dumps(updated_configuration),
                        "tool_id": str(row.id),
                        "updated_at": utc_now_naive(),
                    },
                )

        if session is not None:
            await update(session)
            return
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            await update(db_session)
            await db_session.commit()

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
        try:
            validate_credential_scope_allowed(
                credential_scope=cast(CredentialScope, credential_scope),
                allowed_credential_scopes=server.allowed_credential_scopes,
            )
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc
        if status != "active":
            raise McpServiceError("MCP credential upsert only supports active credentials")
        if not isinstance(background_safe, bool):
            raise McpServiceError("background_safe must be a boolean")
        if not isinstance(refreshable, bool):
            raise McpServiceError("refreshable must be a boolean")
        validate_mcp_credential_payload(
            auth_type=cast(Any, auth_type),
            payload=payload,
        )
        encrypted_payload = encrypt_mcp_credential_payload(payload) if auth_type != "none" else None
        token_expires_at = _oauth_token_expires_at(auth_type=auth_type, payload=payload)
        credential_id = str(uuid.uuid4())

        async def write(write_session: AsyncSession) -> McpCredentialRecord:
            result = await write_session.execute(
                sa.text("""
                    INSERT INTO mcp_credentials (
                        id, server_id, credential_scope, user_id, auth_type, encrypted_payload,
                        status, background_safe, refreshable, token_expires_at, created_at, updated_at
                    )
                    VALUES (
                        :id, :server_id, :credential_scope, :user_id, :auth_type, CAST(:encrypted_payload AS jsonb),
                        :status, :background_safe, :refreshable, :token_expires_at, :created_at, :updated_at
                    )
                    ON CONFLICT (server_id, credential_scope, (COALESCE(user_id, ''))) DO UPDATE SET
                        auth_type = EXCLUDED.auth_type,
                        encrypted_payload = EXCLUDED.encrypted_payload,
                        status = EXCLUDED.status,
                        background_safe = EXCLUDED.background_safe,
                        refreshable = EXCLUDED.refreshable,
                        token_expires_at = EXCLUDED.token_expires_at,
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
                    "created_at": utc_now_naive(),
                    "updated_at": utc_now_naive(),
                },
            )
            return _row_to_credential(result.fetchone())

        if session is not None:
            return await write(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            credential = await write(db_session)
            await db_session.commit()
            return credential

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

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

    @staticmethod
    async def list_visible_credential_summaries_by_server(
        *,
        server_ids: list[str],
        user_id: str | None,
        session: AsyncSession | None = None,
    ) -> dict[str, list[McpCredentialSummaryRecord]]:
        server_uuids = [_require_uuid(server_id, field_name="server_ids") for server_id in server_ids]
        if user_id is not None and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
            raise McpServiceError("user_id must be a non-empty unpadded string")
        grouped: dict[str, list[McpCredentialSummaryRecord]] = {server_id: [] for server_id in server_uuids}
        if not server_uuids:
            return grouped

        async def fetch(read_session: AsyncSession) -> dict[str, list[McpCredentialSummaryRecord]]:
            result = await read_session.execute(
                sa.text("""
                    SELECT server_id, credential_scope, user_id, auth_type, status, background_safe, refreshable
                    FROM mcp_credentials
                    WHERE server_id = ANY(CAST(:server_ids AS uuid[]))
                      AND (
                        credential_scope = 'tenant'
                        OR (credential_scope = 'user' AND user_id = CAST(:user_id AS text))
                      )
                    ORDER BY server_id ASC, credential_scope ASC, created_at DESC
                """),
                {"server_ids": server_uuids, "user_id": user_id},
            )
            summaries = {server_id: [] for server_id in server_uuids}
            for row in result.fetchall():
                summary = _row_to_credential_summary(row)
                summaries[summary.server_id].append(summary)
            return summaries

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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
        session: AsyncSession | None = None,
    ) -> McpCredentialRecord | None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")
        if not isinstance(auth_type, str) or auth_type not in AUTH_TYPES:
            raise McpServiceError("auth_type is not supported")
        if status not in {"active", "disabled"}:
            raise McpServiceError("MCP credential status must be active or disabled")
        if background_safe is not None and not isinstance(background_safe, bool):
            raise McpServiceError("background_safe must be a boolean")
        if refreshable is not None and not isinstance(refreshable, bool):
            raise McpServiceError("refreshable must be a boolean")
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
                    "updated_at": utc_now_naive(),
                },
            )
            return _row_to_credential(result.fetchone())

        if session is not None:
            return await write(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            credential = await write(db_session)
            await db_session.commit()
            return credential

    @staticmethod
    async def set_credential_needs_reauth(
        *,
        server_id: str,
        credential_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        """Flip an MCP credential to ``needs_reauth`` so it can no longer be used.

        Idempotent: a credential already in ``needs_reauth`` stays there. The
        encrypted payload is left intact so an operator can inspect the dead
        grant; ``headers_for_credential`` already blocks any status != active.
        Returns True when a matching row was updated.
        """
        server_uuid = _require_uuid(server_id, field_name="server_id")
        credential_uuid = _require_uuid(credential_id, field_name="credential_id")

        async def write(write_session: AsyncSession) -> bool:
            result = await write_session.execute(
                sa.text("""
                    UPDATE mcp_credentials
                    SET status = 'needs_reauth',
                        updated_at = :updated_at
                    WHERE server_id = :server_id
                      AND id = :credential_id
                      AND auth_type = 'oauth'
                """),
                {
                    "server_id": server_uuid,
                    "credential_id": credential_uuid,
                    "updated_at": utc_now_naive(),
                },
            )
            return result.rowcount > 0

        if session is not None:
            return await write(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            updated = await write(db_session)
            await db_session.commit()
            return updated

    @staticmethod
    async def list_oauth_credentials_due_for_refresh(
        *,
        within_seconds: int,
        session: AsyncSession | None = None,
    ) -> list[McpCredentialRecord]:
        """Return active, refreshable oauth credentials expiring within the window.

        Used by the background refresh worker. Filters to oauth rows that are
        active, refreshable, have a recorded expiry, and whose expiry lands at or
        before ``now + within_seconds`` (naive UTC comparison).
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
                      AND refreshable IS TRUE
                      AND token_expires_at IS NOT NULL
                      AND token_expires_at <= :threshold
                    ORDER BY token_expires_at ASC
                """),
                {"threshold": threshold},
            )
            return [_row_to_credential(row) for row in result.fetchall()]

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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
                    DELETE FROM mcp_credentials
                    WHERE server_id = :server_id
                      AND id = :credential_id
                """),
                {"server_id": server_uuid, "credential_id": credential_uuid},
            )
            return result.rowcount > 0

        if session is not None:
            return await delete(session)
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            deleted = await delete(db_session)
            await db_session.commit()
            return deleted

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

        if session is not None:
            return await fetch(session)
        async with (await get_database()).async_session_factory() as raw_session:
            return await fetch(cast(AsyncSession, raw_session))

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
        if server.status != "active":
            raise McpServiceError(f"MCP server '{server.name}' is not active")
        discovery = await cls._client.discover(server.endpoint_url, headers=headers)
        await cls.update_server_catalog(server.id, discovery=discovery, session=session)
        return discovery

    @staticmethod
    async def update_server_catalog(
        server_id: str,
        *,
        discovery: McpDiscoveryResult,
        session: AsyncSession | None = None,
    ) -> None:
        server_uuid = _require_uuid(server_id, field_name="server_id")
        payload = discovery.catalog_payload()
        latest_tool_digests = {tool.remote_tool_name: tool.digest for tool in discovery.tools}

        async def update(write_session: AsyncSession) -> None:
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
            rows = await write_session.execute(
                sa.text("""
                    SELECT id, name, configuration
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
            for row in catalog_rows:
                configuration = row.configuration
                if not isinstance(configuration, dict):
                    raise McpServiceError(f"Imported MCP tool '{row.id}' has non-object configuration")
                mcp_config = configuration.get("mcp")
                if not isinstance(mcp_config, dict):
                    raise McpServiceError(f"Imported MCP tool '{row.id}' is missing configuration.mcp")
                remote_tool_name = mcp_config.get("remote_tool_name")
                imported_tool_digest = mcp_config.get("tool_digest")
                if not isinstance(remote_tool_name, str) or not isinstance(imported_tool_digest, str):
                    raise McpServiceError(f"Imported MCP tool '{row.id}' has invalid MCP catalog metadata")

                next_status = _catalog_status_for_imported_tool(
                    latest_tool_digests=latest_tool_digests,
                    remote_tool_name=remote_tool_name,
                    imported_tool_digest=imported_tool_digest,
                )
                if mcp_config.get("catalog_status") == next_status:
                    continue

                updated_mcp_config = dict(mcp_config)
                updated_mcp_config["catalog_status"] = next_status
                updated_configuration = dict(configuration)
                updated_configuration["mcp"] = updated_mcp_config
                await write_session.execute(
                    sa.text("""
                        UPDATE tools
                        SET configuration = CAST(:configuration AS jsonb),
                            updated_at = :updated_at
                        WHERE id = :tool_id
                    """),
                    {
                        "configuration": json.dumps(updated_configuration),
                        "tool_id": str(row.id),
                        "updated_at": utc_now_naive(),
                    },
                )

        if session is not None:
            await update(session)
            return
        async with (await get_database()).async_session_factory() as raw_session:
            db_session = cast(AsyncSession, raw_session)
            await update(db_session)
            await db_session.commit()

    @classmethod
    async def import_tool(
        cls,
        *,
        server_id: str,
        remote_tool_name: str,
        created_by_user_id: str,
        credential_scope_policy: CredentialScopePolicy,
        catalog_status: CatalogStatus = "active",
        session: AsyncSession | None = None,
    ):
        try:
            remote_tool_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc
        if not isinstance(credential_scope_policy, str) or credential_scope_policy not in CREDENTIAL_SCOPE_POLICIES:
            raise McpServiceError("credential_scope_policy is not supported")
        if not isinstance(catalog_status, str) or catalog_status not in CATALOG_STATUSES:
            raise McpServiceError("catalog_status is not supported")
        server = await cls.get_server(server_id, session=session)
        if server is None:
            raise McpServiceError(f"MCP server '{server_id}' was not found")
        if server.status != "active":
            raise McpServiceError(f"MCP server '{server.name}' is not active")
        try:
            validate_credential_scope_policy_allowed(
                credential_scope_policy=credential_scope_policy,
                allowed_credential_scopes=server.allowed_credential_scopes,
            )
        except ValueError as exc:
            raise McpServiceError(str(exc)) from exc
        catalog = server.last_catalog
        if not isinstance(catalog, dict) or not isinstance(catalog.get("tools"), list):
            raise McpServiceError("Discover the MCP server catalog before importing tools")

        tool_entry = None
        for entry in catalog["tools"]:
            if isinstance(entry, dict) and entry.get("remote_tool_name") == remote_tool_name:
                tool_entry = entry
                break
        if tool_entry is None:
            raise McpServiceError(f"MCP tool '{remote_tool_name}' was not found in the server catalog")
        discovered = _discovered_tool_from_catalog(tool_entry)

        try:
            return await ToolService.create_mcp_tool(
                user_id=created_by_user_id,
                name=build_agentflow_tool_name(server_name=server.name, remote_tool_name=discovered.remote_tool_name),
                description=discovered.description,
                mcp_config={
                    "server_id": server.id,
                    "remote_tool_name": discovered.remote_tool_name,
                    "input_schema": discovered.input_schema,
                    "output_schema": discovered.output_schema,
                    "tool_digest": discovered.digest,
                    "credential_scope_policy": credential_scope_policy,
                    "catalog_status": catalog_status,
                },
                display_name=discovered.title,
                session=session,
            )
        except (TypeError, ValueError) as exc:
            raise McpServiceError(str(exc)) from exc

    @classmethod
    async def provision_catalog_tools_to_agent(
        cls,
        *,
        server: McpServerRecord,
        discovery: McpDiscoveryResult,
        created_by_user_id: str,
        credential_scope_policy: CredentialScopePolicy,
        agent_name: str,
    ) -> list[str]:
        """Import, globally enable, and assign freshly-discovered MCP tools to ``agent_name``.

        Only catalog tools that are not already imported for this server are touched, so
        an admin who later disables or unassigns a tool is not overridden when a credential
        is reconnected or rotated. Import, the global enable flag, and the agent assignment
        are each individually idempotent. Returns the agentflow tool names that were freshly
        provisioned (empty when the catalog had no new tools or the target agent is absent).
        """
        database = await get_database()
        agent = await database.get_agent_by_name(agent_name)
        if agent is None or not agent.id:
            logger.warning(f"Skipping MCP auto-provision: agent '{agent_name}' was not found")
            return []

        existing = await cls.list_imported_tools(server.id)
        existing_remote_names = {
            entry.configuration["mcp"]["remote_tool_name"]
            for entry in existing
            if isinstance(entry.configuration, dict) and isinstance(entry.configuration.get("mcp"), dict)
        }

        provisioned: list[str] = []
        for discovered in discovery.tools:
            if discovered.remote_tool_name in existing_remote_names:
                continue
            try:
                tool_data = await cls.import_tool(
                    server_id=server.id,
                    remote_tool_name=discovered.remote_tool_name,
                    created_by_user_id=created_by_user_id,
                    credential_scope_policy=credential_scope_policy,
                    catalog_status="active",
                )
            except IntegrityError:
                # Raced with a concurrent import; the row now exists, leave it untouched.
                continue
            # Enable + assign per tool so one tool's failure neither aborts the batch nor
            # leaves a half-provisioned tool counted as provisioned. A tool that imports but
            # fails to enable/assign is logged for manual follow-up; the rest still land.
            try:
                await ToolService.set_tool_active(tool_data.id, True)
                await database.assign_tool_to_agent(agent.id, tool_data.id)
            except Exception as exc:  # noqa: BLE001 - one tool must not abort provisioning the rest
                logger.warning(
                    f"MCP auto-provision imported '{tool_data.name}' but could not enable/assign it: "
                    f"{redact_text(str(exc))}",
                    event="mcp.auto_provision_tool_failed",
                    data={"server_id": server.id, "tool_name": tool_data.name, "agent_name": agent_name},
                )
                continue
            provisioned.append(tool_data.name)
        return provisioned
