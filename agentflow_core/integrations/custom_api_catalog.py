"""Read tenant API definitions without loading tool creation and execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.connections.workspace_keys import (
    INTEGRATION_STATUS_CONFIGURED,
    INTEGRATION_STATUS_UNCONFIGURED,
    StoredKeyState,
    stored_key_states,
)
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import CustomApiIntegrationModel
from agentflow_core.integrations.custom_api_models import (
    CUSTOM_API_CREATED_VIA,
    custom_api_storage_integration_id,
    validate_custom_api_slug,
)
from agentflow_core.utils.db_session import session_scope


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


class CustomApiCatalog:
    """Read tenant API definitions without loading tool creation and execution."""

    async def list_integrations(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> list[CustomApiIntegrationRecord]:
        async with tenant_context(tenant_id), session_scope(await get_database(), session) as scoped:
            definitions = (
                (
                    await scoped.execute(
                        sa.select(CustomApiIntegrationModel)
                        .where(CustomApiIntegrationModel.live())
                        .order_by(CustomApiIntegrationModel.display_name, CustomApiIntegrationModel.id)
                    )
                )
                .scalars()
                .all()
            )
            if not definitions:
                return []
            ids = [str(item.id) for item in definitions]
            key_states = await stored_key_states(
                scoped, provider_ids=tuple(custom_api_storage_integration_id(item_id) for item_id in ids)
            )
            tool_rows = (
                await scoped.execute(
                    sa.text(
                        """
                            SELECT t.name, t.extra_metadata->>'custom_api_integration_id' AS integration_id,
                                   array_agg(at.agent_id ORDER BY at.agent_id)
                                       FILTER (WHERE at.archived_at IS NULL) AS agent_ids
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
                    key_states.get(custom_api_storage_integration_id(str(definition.id))),
                    bindings[str(definition.id)],
                )
                for definition in definitions
            ]

    async def get_integration(
        self, tenant_id: str, integration_id: str, *, session: AsyncSession | None = None
    ) -> CustomApiIntegrationRecord | None:
        for integration in await self.list_integrations(tenant_id, session=session):
            if integration.id == integration_id or integration.slug == integration_id:
                return integration
        return None

    async def get_runtime_definition(
        self, tenant_id: str, integration_id: str, *, session: AsyncSession | None = None
    ) -> CustomApiRuntimeDefinition | None:
        try:
            predicate = CustomApiIntegrationModel.id == uuid.UUID(integration_id)
        except (TypeError, ValueError):
            predicate = CustomApiIntegrationModel.slug == validate_custom_api_slug(integration_id)
        async with tenant_context(tenant_id), session_scope(await get_database(), session) as scoped:
            row = (
                await scoped.execute(
                    sa.select(CustomApiIntegrationModel).where(
                        predicate,
                        CustomApiIntegrationModel.live(),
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
            is_active=row.archived_at is None,
            auth_query_param=row.auth_query_param,
            test_method=row.test_method,
            test_path=row.test_path,
        )

    @staticmethod
    def _record(
        row: CustomApiIntegrationModel,
        key: StoredKeyState | None,
        bindings: list[tuple[str, str | None]],
    ) -> CustomApiIntegrationRecord:
        auth_type = cast(str, row.auth_type)
        configured = auth_type == "none" or (key is not None and key.configured)
        return CustomApiIntegrationRecord(
            id=str(row.id),
            slug=row.slug,
            display_name=row.display_name,
            description=row.description,
            base_url=row.base_url,
            auth_type=row.auth_type,
            auth_header_name=row.auth_header_name,
            revision=row.revision,
            is_active=row.archived_at is None,
            auth_query_param=row.auth_query_param,
            test_method=row.test_method,
            test_path=row.test_path,
            configured=configured,
            last_four=key.last_four if key is not None else None,
            status=(
                key.status
                if key is not None
                else (INTEGRATION_STATUS_CONFIGURED if auth_type == "none" else INTEGRATION_STATUS_UNCONFIGURED)
            ),
            last_tested_at=key.last_tested_at if key is not None else None,
            last_test_error=key.last_test_error if key is not None else None,
            tool_bindings=tuple(bindings),
        )


_catalog = CustomApiCatalog()


def get_custom_api_catalog() -> CustomApiCatalog:
    return _catalog
