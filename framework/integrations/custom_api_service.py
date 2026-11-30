"""Tenant service for custom HTTP API integration definitions and tools."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
import json
from typing import Any, cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import CustomApiIntegrationModel, TenantIntegrationModel
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.identity.principal import PrincipalKind
from framework.integrations.custom_api_models import (
    CUSTOM_API_CONFIG_KEY,
    CUSTOM_API_CREATED_VIA,
    build_custom_api_operation_configuration,
    build_custom_api_tool_name,
    custom_api_storage_integration_id,
    new_custom_api_integration_id,
    validate_custom_api_auth_header,
    validate_custom_api_auth_type,
    validate_custom_api_base_url,
    validate_custom_api_query_param,
    validate_custom_api_slug,
    validate_custom_api_test_config,
)
from framework.services.admin_audit_log_service import record_audit_event_in_session
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    INTEGRATION_STATUS_CONFIGURED,
    INTEGRATION_STATUS_UNCONFIGURED,
    get_tenant_external_api_key_service,
)
from framework.services.tool_service import ToolService, validate_stored_argument_settings
from framework.tools.tool import reject_reserved_tool_parameters
from framework.utils.datetime_utils import utc_now_naive

_UNSET = object()


@dataclass(frozen=True, slots=True)
class CustomApiIntegrationRecord:
    id: str
    slug: str
    display_name: str
    description: str
    base_url: str
    auth_type: str
    auth_header_name: str | None
    revision: int
    is_active: bool
    configured: bool
    last_four: str | None
    status: str
    last_tested_at: datetime | None
    last_test_error: str | None
    tool_bindings: tuple[tuple[str, str | None], ...]
    auth_query_param: str | None = None
    test_method: str = "GET"
    test_path: str | None = None


@dataclass(frozen=True, slots=True)
class CustomApiRuntimeDefinition:
    id: str
    base_url: str
    auth_type: str
    auth_header_name: str | None
    is_active: bool
    auth_query_param: str | None = None
    test_method: str = "GET"
    test_path: str | None = None
    display_name: str = field(kw_only=True)


class CustomApiRevisionConflict(RuntimeError):
    """A supplied catalog revision no longer matches the locked definition."""


def _definition_receipt(row: CustomApiIntegrationModel) -> dict[str, Any]:
    definition = {
        name: getattr(row, name)
        for name in (
            "slug",
            "display_name",
            "description",
            "base_url",
            "auth_type",
            "auth_header_name",
            "auth_query_param",
            "test_method",
            "test_path",
        )
    }
    return {
        "revision": row.revision,
        "available": row.is_active,
        "definition_sha256": hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest(),
    }


async def _catalog_sha256(session: AsyncSession, integration_id: str) -> str:
    """Hash the persisted tool/grant state in SQL without returning private definitions."""
    await session.flush()
    return cast(
        str,
        await session.scalar(
            sa.text("""
        WITH managed AS MATERIALIZED (
            SELECT id, name, description, configuration, available, archived_at
            FROM tools WHERE extra_metadata->>'created_via' = :created_via
              AND extra_metadata->>'custom_api_integration_id' = :integration_id
        )
        SELECT encode(sha256(convert_to(jsonb_build_object(
            'tools', (SELECT jsonb_agg(jsonb_build_object('id', id, 'name', name,
                'description', description, 'configuration', configuration,
                'available', available, 'archived', archived_at IS NOT NULL) ORDER BY id) FROM managed),
            'grants', (SELECT jsonb_agg(jsonb_build_object('tool_id', a.tool_id, 'agent_id', a.agent_id,
                'active', a.is_active, 'config', a.config, 'source', a.assignment_source)
                ORDER BY a.tool_id, a.agent_id)
                FROM agent_tools a JOIN managed m ON m.id=a.tool_id)
        )::text, 'UTF8')), 'hex')
    """),
            {"created_via": CUSTOM_API_CREATED_VIA, "integration_id": integration_id},
        ),
    )


async def _audit_change(
    session: AsyncSession,
    *,
    tenant_id: str,
    user_id: str,
    actor_principal_kind: PrincipalKind,
    integration_id: str,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    await record_audit_event_in_session(
        session,
        tenant_name=tenant_id,
        actor_user_id=user_id,
        actor_principal_kind=actor_principal_kind,
        action=f"custom_api.{action}",
        resource_type="integration",
        resource_id=integration_id,
        before=before,
        after=after,
    )


class CustomApiIntegrationService:
    async def list_integrations(self, tenant_id: str) -> list[CustomApiIntegrationRecord]:
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            definitions = (
                (
                    await session.execute(
                        sa.select(CustomApiIntegrationModel)
                        .where(CustomApiIntegrationModel.deleted_at.is_(None))
                        .order_by(CustomApiIntegrationModel.display_name, CustomApiIntegrationModel.id)
                    )
                )
                .scalars()
                .all()
            )
            if not definitions:
                return []
            ids = [str(item.id) for item in definitions]
            storage_ids = [custom_api_storage_integration_id(item_id) for item_id in ids]
            credential_rows = (
                (
                    await session.execute(
                        sa.select(TenantIntegrationModel).where(
                            TenantIntegrationModel.integration_id.in_(storage_ids),
                            TenantIntegrationModel.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            credentials_by_id = {row.integration_id: row for row in credential_rows}
            tool_rows = (
                await session.execute(
                    sa.text(
                        """
                            SELECT t.name, t.extra_metadata->>'custom_api_integration_id' AS integration_id,
                                   array_agg(at.agent_id ORDER BY at.agent_id)
                                       FILTER (WHERE at.is_active = true) AS agent_ids
                            FROM tools t
                            LEFT JOIN agent_tools at ON at.tool_id = t.id
                            WHERE t.extra_metadata->>'created_via' = :created_via
                              AND t.extra_metadata->>'custom_api_integration_id' = ANY(:integration_ids)
                              AND (t.available = true AND t.archived_at IS NULL)
                            GROUP BY t.id, t.name
                            ORDER BY t.name
                            """
                    ),
                    {"created_via": CUSTOM_API_CREATED_VIA, "integration_ids": ids},
                )
            ).all()
            bindings: dict[str, list[tuple[str, str | None]]] = {item_id: [] for item_id in ids}
            for row in tool_rows:
                agent_ids = list(row.agent_ids or [])
                if agent_ids:
                    bindings[str(row.integration_id)].extend((str(row.name), str(agent_id)) for agent_id in agent_ids)
                else:
                    bindings[str(row.integration_id)].append((str(row.name), None))
            return [
                self._record(
                    definition,
                    credentials_by_id.get(custom_api_storage_integration_id(str(definition.id))),
                    bindings[str(definition.id)],
                )
                for definition in definitions
            ]

    async def get_integration(self, tenant_id: str, integration_id: str) -> CustomApiIntegrationRecord | None:
        for integration in await self.list_integrations(tenant_id):
            if integration.id == integration_id or integration.slug == integration_id:
                return integration
        return None

    async def get_runtime_definition(self, tenant_id: str, integration_id: str) -> CustomApiRuntimeDefinition | None:
        try:
            predicate = CustomApiIntegrationModel.id == uuid.UUID(integration_id)
        except (TypeError, ValueError):
            predicate = CustomApiIntegrationModel.slug == validate_custom_api_slug(integration_id)
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = (
                await session.execute(
                    sa.select(CustomApiIntegrationModel).where(
                        predicate,
                        CustomApiIntegrationModel.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return None
        return CustomApiRuntimeDefinition(
            id=str(row.id),
            display_name=row.display_name,
            base_url=row.base_url,
            auth_type=row.auth_type,
            auth_header_name=row.auth_header_name,
            is_active=row.is_active,
            auth_query_param=row.auth_query_param,
            test_method=row.test_method,
            test_path=row.test_path,
        )

    async def create_integration(
        self,
        *,
        tenant_id: str,
        slug: str,
        display_name: str,
        description: str,
        base_url: str,
        auth_type: str,
        auth_header_name: str | None,
        api_key: str | None,
        operations: list[dict[str, Any]],
        agent_ids: list[str],
        user_id: str,
        actor_principal_kind: PrincipalKind,
        auth_query_param: str | None = None,
        test_method: str = "GET",
        test_path: str | None = None,
    ) -> CustomApiIntegrationRecord:
        integration_id = new_custom_api_integration_id()
        slug, display_name, description, base_url, auth_type, auth_header_name = self._validate_definition(
            slug=slug,
            display_name=display_name,
            description=description,
            base_url=base_url,
            auth_type=auth_type,
            auth_header_name=auth_header_name,
        )
        if slug in INTEGRATION_SPECS:
            raise ValueError("slug is reserved by a built-in integration")
        test_method, test_path = validate_custom_api_test_config(test_method, test_path)
        if auth_type == "api_key_query":
            auth_query_param = validate_custom_api_query_param(auth_query_param)
        elif auth_query_param is not None:
            raise ValueError("auth_query_param is only valid for query API keys")
        if api_key is not None and any(char in api_key for char in "\r\n"):
            raise ValueError("api_key must not contain line breaks")
        if auth_type != "none" and (not isinstance(api_key, str) or not api_key.strip()):
            raise ValueError("api_key auth requires a non-empty api_key")
        if auth_type == "none" and api_key is not None:
            raise ValueError("no-auth integrations must not provide api_key")

        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = CustomApiIntegrationModel(
                id=uuid.UUID(integration_id),
                slug=slug,
                display_name=display_name,
                description=description,
                base_url=base_url,
                auth_type=auth_type,
                auth_header_name=auth_header_name,
                auth_query_param=auth_query_param,
                test_method=test_method,
                test_path=test_path,
                created_by_user_id=user_id,
                updated_by_user_id=user_id,
            )
            session.add(row)
            await session.flush()
            if api_key is not None:
                await get_tenant_external_api_key_service().save_credentials(
                    tenant_id=tenant_id,
                    integration_id=custom_api_storage_integration_id(integration_id),
                    credentials={"api_key": api_key},
                    valid_field_ids={"api_key"},
                    user_id=user_id,
                    session=session,
                )
            await self._replace_operations(
                session=session,
                integration_id=integration_id,
                slug=slug,
                operations=operations,
                agent_ids=agent_ids,
                user_id=user_id,
            )
            after = _definition_receipt(row)
            after["configured"] = api_key is not None
            after["catalog_sha256"] = await _catalog_sha256(session, integration_id)
            after["operations_sha256"] = hashlib.sha256(json.dumps(operations, sort_keys=True).encode()).hexdigest()
            after["agent_ids"] = sorted(agent_ids)
            await _audit_change(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_principal_kind=actor_principal_kind,
                integration_id=integration_id,
                action="create",
                before=None,
                after=after,
            )
            await session.commit()
        created = await self.get_integration(tenant_id, integration_id)
        if created is None:
            raise RuntimeError("Custom API integration was not created")
        return created

    async def update_integration(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        expected_revision: int,
        display_name: str,
        description: str,
        base_url: str,
        auth_header_name: str | None,
        user_id: str,
        actor_principal_kind: PrincipalKind,
        test_path: str | None | object = _UNSET,
    ) -> CustomApiIntegrationRecord | None:
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        base_url = validate_custom_api_base_url(base_url)
        display_name = self._required_text(display_name, "display_name", max_length=255)
        description = self._required_text(description, "description")
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = (
                await session.execute(
                    sa.select(CustomApiIntegrationModel)
                    .where(
                        CustomApiIntegrationModel.id == uuid.UUID(integration_id),
                        CustomApiIntegrationModel.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            current_revision = cast(int, row.revision)
            if current_revision != expected_revision:
                raise CustomApiRevisionConflict(
                    f"Integration revision conflict: expected {expected_revision}, found {current_revision}"
                )
            before = _definition_receipt(row)
            auth_type = cast(str, row.auth_type)
            header = (
                validate_custom_api_auth_header(auth_header_name)
                if auth_type == "api_key"
                else ("Authorization" if auth_type == "bearer" else None)
            )
            row.display_name = display_name
            row.description = description
            row.base_url = base_url
            row.auth_header_name = header
            if test_path is not _UNSET:
                _, validated_path = validate_custom_api_test_config(cast(str, row.test_method), cast(Any, test_path))
                row.test_path = validated_path
            row.revision = current_revision + 1
            row.updated_by_user_id = user_id
            await _audit_change(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_principal_kind=actor_principal_kind,
                integration_id=integration_id,
                action="update",
                before=before,
                after=_definition_receipt(row),
            )
            await session.commit()
        return await self.get_integration(tenant_id, integration_id)

    async def replace_operations(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        expected_revision: int,
        operations: list[dict[str, Any]],
        agent_ids: list[str],
        user_id: str,
        actor_principal_kind: PrincipalKind,
    ) -> CustomApiIntegrationRecord | None:
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = (
                await session.execute(
                    sa.select(CustomApiIntegrationModel)
                    .where(
                        CustomApiIntegrationModel.id == uuid.UUID(integration_id),
                        CustomApiIntegrationModel.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            current_revision = cast(int, row.revision)
            if current_revision != expected_revision:
                raise CustomApiRevisionConflict(
                    f"Integration revision conflict: expected {expected_revision}, found {current_revision}"
                )
            before = _definition_receipt(row)
            before["catalog_sha256"] = await _catalog_sha256(session, integration_id)
            await self._replace_operations(
                session=session,
                integration_id=integration_id,
                slug=row.slug,
                operations=operations,
                agent_ids=agent_ids,
                user_id=user_id,
            )
            row.revision = current_revision + 1
            row.updated_by_user_id = user_id
            after = _definition_receipt(row)
            after["catalog_sha256"] = await _catalog_sha256(session, integration_id)
            after["operations_sha256"] = hashlib.sha256(json.dumps(operations, sort_keys=True).encode()).hexdigest()
            after["agent_ids"] = sorted(agent_ids)
            await _audit_change(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_principal_kind=actor_principal_kind,
                integration_id=integration_id,
                action="operations.replace",
                before=before,
                after=after,
            )
            await session.commit()
        return await self.get_integration(tenant_id, integration_id)

    async def save_api_key(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        api_key: str,
        user_id: str,
        actor_principal_kind: PrincipalKind,
    ) -> bool:
        if not isinstance(api_key, str) or not api_key.strip() or any(char in api_key for char in "\r\n"):
            raise ValueError("api_key must be non-empty and must not contain line breaks")
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = await session.scalar(
                sa.select(CustomApiIntegrationModel)
                .where(
                    CustomApiIntegrationModel.id == uuid.UUID(integration_id),
                    CustomApiIntegrationModel.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                return False
            if cast(str, row.auth_type) == "none":
                raise ValueError("This custom API integration uses no authentication")
            await get_tenant_external_api_key_service().save_credentials(
                tenant_id=tenant_id,
                integration_id=custom_api_storage_integration_id(integration_id),
                credentials={"api_key": api_key},
                valid_field_ids={"api_key"},
                user_id=user_id,
                session=session,
            )
            await _audit_change(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_principal_kind=actor_principal_kind,
                integration_id=integration_id,
                action="credentials.replace",
                before=None,
                after={"revision": row.revision, "configured": True},
            )
            await session.commit()
        return True

    async def delete_integration(
        self,
        *,
        tenant_id: str,
        integration_id: str,
        user_id: str,
        actor_principal_kind: PrincipalKind,
    ) -> bool:
        async with tenant_context(tenant_id), (await get_database()).async_session_factory() as session:
            row = await session.scalar(
                sa.select(CustomApiIntegrationModel)
                .where(
                    CustomApiIntegrationModel.id == uuid.UUID(integration_id),
                    CustomApiIntegrationModel.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                return False
            before = _definition_receipt(row)
            before["catalog_sha256"] = await _catalog_sha256(session, integration_id)
            managed_tool_names = (
                await session.execute(
                    sa.text(
                        """
                        SELECT name FROM tools
                        WHERE extra_metadata->>'created_via' = :created_via
                          AND extra_metadata->>'custom_api_integration_id' = :integration_id
                        """
                    ),
                    {"created_via": CUSTOM_API_CREATED_VIA, "integration_id": integration_id},
                )
            ).scalars()
            if any(not is_tool_exposed_in_catalog(str(name)) for name in managed_tool_names):
                raise ValueError("Unknown integration id")
            await session.execute(
                sa.update(CustomApiIntegrationModel)
                .where(
                    CustomApiIntegrationModel.id == uuid.UUID(integration_id),
                    CustomApiIntegrationModel.deleted_at.is_(None),
                )
                .values(is_active=False, deleted_at=sa.func.now(), updated_by_user_id=user_id)
            )
            await session.execute(
                sa.update(TenantIntegrationModel)
                .where(
                    TenantIntegrationModel.integration_id == custom_api_storage_integration_id(integration_id),
                    TenantIntegrationModel.deleted_at.is_(None),
                )
                .values(is_active=False, deleted_at=sa.func.now(), updated_by_user_id=user_id)
            )
            await session.execute(
                sa.text(
                    """
                        UPDATE agent_tools SET is_active = false, updated_at = :now
                        WHERE tool_id IN (
                            SELECT id FROM tools
                            WHERE extra_metadata->>'created_via' = :created_via
                              AND extra_metadata->>'custom_api_integration_id' = :integration_id
                        )
                        """
                ),
                {
                    "now": utc_now_naive(),
                    "created_via": CUSTOM_API_CREATED_VIA,
                    "integration_id": integration_id,
                },
            )
            await session.execute(
                sa.text(
                    """
                        UPDATE tools SET archived_at = :now, updated_at = :now
                        WHERE archived_at IS NULL
                          AND extra_metadata->>'created_via' = :created_via
                          AND extra_metadata->>'custom_api_integration_id' = :integration_id
                        """
                ),
                {
                    "now": utc_now_naive(),
                    "created_via": CUSTOM_API_CREATED_VIA,
                    "integration_id": integration_id,
                },
            )
            await _audit_change(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_principal_kind=actor_principal_kind,
                integration_id=integration_id,
                action="delete",
                before=before,
                after={
                    "revision": row.revision,
                    "available": False,
                    "deleted": True,
                    "catalog_sha256": await _catalog_sha256(session, integration_id),
                },
            )
            await session.commit()
        return True

    async def _replace_operations(
        self,
        *,
        session: AsyncSession,
        integration_id: str,
        slug: str,
        operations: list[dict[str, Any]],
        agent_ids: list[str],
        user_id: str,
    ) -> None:
        if len(operations) > 100:
            raise ValueError("A custom API integration supports at most 100 operations")
        if len(set(agent_ids)) != len(agent_ids):
            raise ValueError("agent_ids must not contain duplicates")
        if agent_ids:
            found = set(
                (
                    await session.execute(
                        sa.text("SELECT id FROM agents WHERE id = ANY(:agent_ids) AND is_active = true"),
                        {"agent_ids": agent_ids},
                    )
                ).scalars()
            )
            missing = sorted(set(agent_ids) - found)
            if missing:
                raise ValueError(f"Unknown or inactive agent ids: {missing}")

        prepared: dict[str, tuple[str, str, dict[str, Any], dict[str, Any]]] = {}
        for operation in operations:
            key = operation["key"]
            if key in prepared:
                raise ValueError(f"Duplicate operation key {key!r}")
            config, input_schema = build_custom_api_operation_configuration(
                integration_id=integration_id,
                operation_key=key,
                method=operation["method"],
                path=operation["path"],
                parameters=operation.get("parameters", []),
                request_body_schema=operation.get("request_body_schema"),
                request_body_required=operation.get("request_body_required", False),
            )
            name = build_custom_api_tool_name(slug, key)
            reject_reserved_tool_parameters(name, input_schema)
            description = self._required_text(operation["description"], f"operation {key!r} description")
            prepared[key] = (name, description, config, input_schema)

        existing_rows = (
            await session.execute(
                sa.text(
                    """
                    SELECT * FROM tools
                    WHERE extra_metadata->>'created_via' = :created_via
                      AND extra_metadata->>'custom_api_integration_id' = :integration_id
                    """
                ),
                {"created_via": CUSTOM_API_CREATED_VIA, "integration_id": integration_id},
            )
        ).all()
        existing_by_key = {
            str(row.extra_metadata.get("custom_api_operation_key")): ToolService._row_to_tool_data(row)
            for row in existing_rows
        }
        hidden_existing_keys = {
            key for key, tool in existing_by_key.items() if not is_tool_exposed_in_catalog(tool.name)
        }
        hidden_prepared_names = sorted(
            name for name, _description, _config, _schema in prepared.values() if not is_tool_exposed_in_catalog(name)
        )
        if hidden_prepared_names:
            raise ValueError("Generated tool name is unavailable in this installation")
        names = [entry[0] for entry in prepared.values()]
        if names:
            collisions = (
                (
                    await session.execute(
                        sa.text(
                            """
                        SELECT name FROM tools
                        WHERE name = ANY(:names)
                          AND COALESCE(extra_metadata->>'custom_api_integration_id', '') <> :integration_id
                        """
                        ),
                        {"names": names, "integration_id": integration_id},
                    )
                )
                .scalars()
                .all()
            )
            if collisions:
                raise ValueError(f"Generated tool names already exist: {sorted(collisions)}")

        now = utc_now_naive()
        active_tool_ids: list[str] = []
        for key, (name, description, config, _input_schema) in prepared.items():
            existing = existing_by_key.get(key)
            if existing is None:
                created = await ToolService.create_custom_api_tool(
                    user_id=user_id,
                    name=name,
                    description=description,
                    custom_api_config=config,
                    metadata={"custom_api_integration_id": integration_id, "custom_api_operation_key": key},
                    session=session,
                )
                active_tool_ids.append(created.id)
                continue
            configuration = {
                **existing.configuration,
                CUSTOM_API_CONFIG_KEY: config,
            }
            validate_stored_argument_settings(
                replace(existing, name=name, description=description, configuration=configuration)
            )
            metadata = {**existing.metadata, "version": int(existing.metadata.get("version") or 1) + 1}
            await session.execute(
                sa.text(
                    """
                    UPDATE tools SET name = :name, description = :description,
                        configuration = CAST(:configuration AS jsonb),
                        extra_metadata = CAST(:metadata AS jsonb), archived_at = NULL, updated_at = :now
                    WHERE id = :tool_id
                    """
                ),
                {
                    "tool_id": existing.id,
                    "name": name,
                    "description": description,
                    "configuration": json.dumps(configuration),
                    "metadata": json.dumps(metadata),
                    "now": now,
                },
            )
            active_tool_ids.append(existing.id)

        removed_ids = [
            row.id for key, row in existing_by_key.items() if key not in prepared and key not in hidden_existing_keys
        ]
        if removed_ids:
            await session.execute(
                sa.text(
                    "UPDATE tools SET archived_at = :now, updated_at = :now "
                    "WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL"
                ),
                {"ids": removed_ids, "now": now},
            )
        existing_tool_ids = [str(row.id) for key, row in existing_by_key.items() if key not in hidden_existing_keys]
        managed_tool_ids = list(dict.fromkeys([*existing_tool_ids, *active_tool_ids]))
        if managed_tool_ids:
            await session.execute(
                sa.text(
                    """
                    UPDATE agent_tools SET is_active = false, updated_at = :now
                    WHERE tool_id = ANY(CAST(:tool_ids AS uuid[]))
                    """
                ),
                {"tool_ids": managed_tool_ids, "now": now},
            )
        if agent_ids and active_tool_ids:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                    SELECT agent_id, tool_id, '{}'::jsonb, true, 'user'
                    FROM unnest(CAST(:agent_ids AS text[])) AS agent_id
                    CROSS JOIN unnest(CAST(:tool_ids AS uuid[])) AS tool_id
                    ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                        is_active = true, assignment_source = 'user', updated_at = now()
                    """
                ),
                {"agent_ids": agent_ids, "tool_ids": active_tool_ids},
            )

    @staticmethod
    def _record(
        row: CustomApiIntegrationModel,
        credential: TenantIntegrationModel | None,
        bindings: list[tuple[str, str | None]],
    ) -> CustomApiIntegrationRecord:
        metadata = credential.credentials_metadata if credential is not None else {}
        api_key_metadata = metadata.get("api_key") if isinstance(metadata, dict) else None
        auth_type = cast(str, row.auth_type)
        credential_is_active = bool(cast(Any, credential).is_active) if credential is not None else False
        configured = auth_type == "none" or (
            credential is not None
            and credential_is_active
            and isinstance(api_key_metadata, dict)
            and bool(api_key_metadata.get("last_four"))
        )
        return CustomApiIntegrationRecord(
            id=str(row.id),
            slug=row.slug,
            display_name=row.display_name,
            description=row.description,
            base_url=row.base_url,
            auth_type=row.auth_type,
            auth_header_name=row.auth_header_name,
            revision=row.revision,
            is_active=row.is_active,
            auth_query_param=row.auth_query_param,
            test_method=row.test_method,
            test_path=row.test_path,
            configured=configured,
            last_four=api_key_metadata.get("last_four") if isinstance(api_key_metadata, dict) else None,
            status=(
                credential.status
                if credential is not None
                else (INTEGRATION_STATUS_CONFIGURED if auth_type == "none" else INTEGRATION_STATUS_UNCONFIGURED)
            ),
            last_tested_at=credential.last_tested_at if credential is not None else None,
            last_test_error=credential.last_test_error if credential is not None else None,
            tool_bindings=tuple(bindings),
        )

    @classmethod
    def _validate_definition(
        cls,
        *,
        slug: str,
        display_name: str,
        description: str,
        base_url: str,
        auth_type: str,
        auth_header_name: str | None,
    ) -> tuple[str, str, str, str, str, str | None]:
        normalized_auth = validate_custom_api_auth_type(auth_type)
        if normalized_auth == "api_key":
            header = validate_custom_api_auth_header(auth_header_name)
        elif normalized_auth == "bearer":
            if auth_header_name not in (None, "Authorization"):
                raise ValueError("Bearer authentication uses Authorization")
            header = "Authorization"
        elif auth_header_name is not None:
            raise ValueError("this auth type must not provide auth_header_name")
        else:
            header = None
        return (
            validate_custom_api_slug(slug),
            cls._required_text(display_name, "display_name", max_length=255),
            cls._required_text(description, "description"),
            validate_custom_api_base_url(base_url),
            normalized_auth,
            header,
        )

    @staticmethod
    def _required_text(value: str, field_name: str, *, max_length: int | None = None) -> str:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(f"{field_name} must be a non-empty unpadded string")
        if max_length is not None and len(value) > max_length:
            raise ValueError(f"{field_name} must be {max_length} characters or fewer")
        return value


_service = CustomApiIntegrationService()


def get_custom_api_integration_service() -> CustomApiIntegrationService:
    return _service


__all__ = [
    "CustomApiIntegrationRecord",
    "CustomApiIntegrationService",
    "CustomApiRuntimeDefinition",
    "get_custom_api_integration_service",
]
