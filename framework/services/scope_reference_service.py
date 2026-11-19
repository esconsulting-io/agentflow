"""Read formal scope references using the caller's tenant transaction."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.migration_models import (
    ArtifactModel,
    KBCreationOperationModel,
    KnowledgeBaseModel,
    ManagedWikiPage,
    PromptBlock,
    ScopedConfigOverrideModel,
    ScopedResourceBindingModel,
    SkillModel,
    TenantMappingModel,
)
from framework.plugins.contracts import ScopeRef


async def has_scope_references_in_session(session: AsyncSession, *, scopes: Sequence[ScopeRef]) -> bool:
    """Check current ownership in one statement, without changing the session.

    Archive callers must already hold their provider's exclusive transaction
    locks. Preclassification catalog owners include retained creation receipts.
    History and runtime snapshots do not confer resource ownership.
    """
    if not scopes:
        return False
    refs = sorted({(scope.provider, scope.scope_type, scope.scope_id) for scope in scopes})
    records = (
        sa.func.jsonb_to_recordset(
            sa.bindparam(
                "scope_refs",
                [dict(zip(("provider", "scope_type", "scope_id"), ref, strict=True)) for ref in refs],
                type_=JSONB,
            )
        )
        .table_valued(sa.column("provider", sa.Text), sa.column("scope_type", sa.Text), sa.column("scope_id", sa.Text))
        .render_derived(with_types=True)
    )
    requested = sa.select(records).cte("requested_scopes")

    def matches(provider, scope_type, scope_id):
        return sa.and_(
            provider == requested.c.provider,
            scope_type == requested.c.scope_type,
            scope_id == requested.c.scope_id,
        )

    binding = ScopedResourceBindingModel
    sources = [
        sa.select(1).select_from(model).join(requested, matches(*columns))
        for model, columns in (
            (
                ScopedConfigOverrideModel,
                (
                    ScopedConfigOverrideModel.provider,
                    ScopedConfigOverrideModel.scope_type,
                    ScopedConfigOverrideModel.scope_id,
                ),
            ),
            (
                TenantMappingModel,
                (
                    TenantMappingModel.provider,
                    TenantMappingModel.external_scope_type,
                    TenantMappingModel.external_scope_id,
                ),
            ),
            (
                ManagedWikiPage,
                (ManagedWikiPage.provider, ManagedWikiPage.owner_scope_type, ManagedWikiPage.owner_scope_id),
            ),
            (
                KnowledgeBaseModel,
                (
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ),
            ),
        )
    ]
    sources.append(
        sa.select(1)
        .select_from(binding)
        .join(
            requested,
            sa.and_(
                binding.provider == requested.c.provider,
                sa.or_(
                    matches(binding.provider, binding.scope_type, binding.scope_id),
                    binding.included_external_scope_ids.op("?")(requested.c.scope_id),
                    binding.excluded_external_scope_ids.op("?")(requested.c.scope_id),
                ),
            ),
        )
    )
    sources.append(
        sa.select(1)
        .select_from(KBCreationOperationModel)
        .join(
            requested,
            matches(
                KBCreationOperationModel.owner_provider,
                KBCreationOperationModel.owner_scope_type,
                KBCreationOperationModel.owner_scope_id,
            ),
        )
        .where(KBCreationOperationModel.status.not_in({"ready", "expired"}))
    )
    sources.append(
        sa.select(1)
        .select_from(PromptBlock)
        .join(
            requested,
            matches(
                PromptBlock.owner_scope["provider"].astext,
                PromptBlock.owner_scope["scope_type"].astext,
                PromptBlock.owner_scope["scope_id"].astext,
            ),
        )
        .where(PromptBlock.is_active.is_(True))
    )
    for kind, catalog in (("skill", SkillModel), ("artifact_type", ArtifactModel)):
        sources.append(
            sa.select(1)
            .select_from(catalog)
            .join(
                requested,
                matches(
                    catalog.owner_scope["provider"].astext,
                    catalog.owner_scope["scope_type"].astext,
                    catalog.owner_scope["scope_id"].astext,
                ),
            )
        )
        sources.append(
            sa.select(1)
            .select_from(binding)
            .join(catalog, sa.and_(binding.resource_type == kind, binding.resource_id == catalog.id.cast(sa.Text)))
            .join(
                requested,
                matches(
                    binding.provider,
                    binding.binding_document["scoped_creation_scope_type"].astext,
                    binding.binding_document["scoped_creation_scope_id"].astext,
                ),
            )
            .where(
                binding.binding_document.contains({"scoped_creation": True}),
                sa.func.jsonb_typeof(binding.binding_document["scoped_creation_scope_type"]) == "string",
                sa.func.jsonb_typeof(binding.binding_document["scoped_creation_scope_id"]) == "string",
            )
        )
    result = await session.execute(sa.select(sa.union_all(*sources).exists()))
    return result.scalar_one()
