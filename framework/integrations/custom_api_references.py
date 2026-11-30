"""Validate saved tool references against the current tenant before persistence."""

from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.connections.store import WORKSPACE_STORED_ACCOUNT
from framework.connections.workspace_keys import CUSTOM_API_KEY_FIELD
from framework.database.connection import get_database
from framework.database.migration_models import ConnectionModel, CustomApiIntegrationModel
from framework.integrations.manifests import INTEGRATION_SPECS


class CustomApiReferenceError(ValueError):
    """A saved-tool dependency is unavailable in the current tenant."""


async def validate_custom_api_references(
    dependencies: list[dict[str, Any]], *, session: AsyncSession | None = None
) -> None:
    references: dict[str, bool] = {}
    for entry in dependencies:
        reference = cast(str, entry.get("integration_id", entry.get("provider_id")))
        if reference in INTEGRATION_SPECS:
            continue
        # Every required declaration must hold; a later optional edge cannot erase it.
        required = entry.get("mode", "required") == "required" and entry.get("required", True)
        references[reference] = references.get(reference, False) or required
    if not references:
        return
    if session is None:
        async with (await get_database()).async_session_factory() as owned_session:
            await validate_custom_api_references(dependencies, session=owned_session)
        return

    # One query for every referenced name/UUID and whether its stored key is usable.
    rows = (
        await session.execute(
            sa.select(CustomApiIntegrationModel, ConnectionModel.id.is_not(None))
            .outerjoin(
                ConnectionModel,
                sa.and_(
                    ConnectionModel.owner_kind == "workspace",
                    ConnectionModel.provider_id
                    == sa.literal("custom_api:") + sa.cast(CustomApiIntegrationModel.id, sa.String),
                    ConnectionModel.external_account_id == WORKSPACE_STORED_ACCOUNT,
                    ConnectionModel.credential_source == "stored",
                    ConnectionModel.status == "active",
                    ConnectionModel.shared_with.is_(None),
                    ConnectionModel.secret_hints.has_key(CUSTOM_API_KEY_FIELD),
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
    for definition, key_stored in rows:
        by_reference[definition.slug] = (definition, key_stored)
        by_reference[str(definition.id)] = (definition, key_stored)
    for reference, required in references.items():
        match = by_reference.get(reference)
        if match is None:
            raise CustomApiReferenceError(
                f"Integration reference {reference!r} does not exist in this tenant. Create it in Integrations first."
            )
        definition, key_stored = match
        if not definition.is_active:
            raise CustomApiReferenceError(f"Integration reference {reference!r} is inactive.")
        if required and definition.auth_type != "none" and not key_stored:
            raise CustomApiReferenceError(
                f"Integration reference {reference!r} is not configured. Save its credentials in Integrations first."
            )
