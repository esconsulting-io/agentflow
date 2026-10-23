"""Validate saved tool references against the current tenant before persistence."""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.database.migration_models import CustomApiIntegrationModel, TenantIntegrationModel
from framework.integrations.manifests import INTEGRATION_SPECS


async def validate_custom_api_references(
    dependencies: list[dict[str, Any]], *, session: AsyncSession | None = None
) -> None:
    references = {
        entry.get("integration_id", entry.get("provider_id")): entry.get("mode", "required") == "required"
        and entry.get("required", True)
        for entry in dependencies
        if entry.get("integration_id", entry.get("provider_id")) not in INTEGRATION_SPECS
    }
    if not references:
        return
    if session is None:
        async with (await get_database()).async_session_factory() as owned_session:
            await validate_custom_api_references(dependencies, session=owned_session)
        return

    # One query for every referenced name/UUID and its credential metadata.
    rows = (
        await session.execute(
            sa.select(CustomApiIntegrationModel, TenantIntegrationModel.encrypted_credentials)
            .outerjoin(
                TenantIntegrationModel,
                sa.and_(
                    TenantIntegrationModel.integration_id
                    == sa.literal("custom_api:") + sa.cast(CustomApiIntegrationModel.id, sa.String),
                    TenantIntegrationModel.deleted_at.is_(None),
                ),
            )
            .where(
                CustomApiIntegrationModel.deleted_at.is_(None),
                sa.or_(
                    CustomApiIntegrationModel.slug.in_(references),
                    sa.cast(CustomApiIntegrationModel.id, sa.String).in_(references),
                ),
            )
        )
    ).all()
    by_reference = {}
    for definition, encrypted in rows:
        by_reference[definition.slug] = (definition, encrypted)
        by_reference[str(definition.id)] = (definition, encrypted)
    for reference, required in references.items():
        match = by_reference.get(reference)
        if match is None:
            raise ValueError(
                f"Integration reference {reference!r} does not exist in this tenant. Create it in Integrations first."
            )
        definition, encrypted = match
        if not definition.is_active:
            raise ValueError(f"Integration reference {reference!r} is inactive.")
        if (
            required
            and definition.auth_type != "none"
            and not (isinstance(encrypted, dict) and encrypted.get("api_key"))
        ):
            raise ValueError(
                f"Integration reference {reference!r} is not configured. Save its credentials in Integrations first."
            )
