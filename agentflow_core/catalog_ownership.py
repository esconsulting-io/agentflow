"""Fresh, bounded ownership resolution for stored and preclassification catalogs."""

from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from agentflow_core.error_codes import ErrorCode
from agentflow_core.plugins.contracts import ScopeRef

CatalogKind = Literal["skill", "artifact_type"]
_TABLES = {"skill": "skills", "artifact_type": "artifacts"}


class CatalogOwnershipError(RuntimeError):
    """An ownership refusal; ``message`` is the class's authored client copy, so handlers never send instance text."""

    code = ErrorCode.CATALOG_OWNERSHIP_UNAVAILABLE
    status = 503
    message = "Catalog ownership is unavailable."

    def __init__(self):
        super().__init__(self.message)


class CatalogOwnershipActivationUnavailable(CatalogOwnershipError):
    code = ErrorCode.CATALOG_OWNERSHIP_ACTIVATION_UNAVAILABLE
    message = "Catalog ownership activation is unavailable."


class CatalogOwnershipUnavailable(CatalogOwnershipActivationUnavailable):
    code = ErrorCode.CATALOG_OWNERSHIP_UNAVAILABLE
    message = "Catalog ownership is unavailable."


class CatalogOwnershipInactive(CatalogOwnershipError):
    code = ErrorCode.CATALOG_OWNERSHIP_INACTIVE
    status = 409
    message = "Scoped resource saving is not activated for this tenant."


@dataclass(frozen=True)
class CatalogOwnershipState:
    state: Literal["inactive", "active"]
    revision: int

    @property
    def held(self) -> bool:
        return self.state == "inactive" and self.revision > 0


async def lock_catalog_ownership_state(session: AsyncSession) -> CatalogOwnershipState:
    """Serialize ownership classification with writers without requiring activation."""
    try:
        row = (
            await session.execute(text("SELECT state,revision FROM catalog_ownership_activation WHERE id=1 FOR SHARE"))
        ).first()
    except DBAPIError as exc:
        if sqlstate(exc) != PG_UNDEFINED_TABLE:
            raise
        raise CatalogOwnershipActivationUnavailable from exc
    if row is None or row.state not in {"inactive", "active"} or type(row.revision) is not int or row.revision < 0:
        raise CatalogOwnershipActivationUnavailable
    return CatalogOwnershipState(row.state, row.revision)


async def require_catalog_writes_available(session: AsyncSession) -> None:
    """Honor an explicit operator hold; never-activated tenants need no activation ceremony."""
    if (await lock_catalog_ownership_state(session)).held:
        raise CatalogOwnershipInactive


async def guard_owned_catalog_write(
    session: AsyncSession, kind: CatalogKind, resource_id: str, *, owner_scope: ScopeRef | None = None
) -> None:
    """Allow normal catalog writes while refusing unresolved ownership."""
    state = await lock_catalog_ownership_state(session)
    owners = await catalog_owners(session, kind, [resource_id])
    if resource_id not in owners:
        table = _TABLES[kind]
        exists = (
            await session.execute(
                text(f"SELECT 1 FROM {table} WHERE id=CAST(:id AS uuid)"),  # noqa: S608  # QRY-5[fixed-identifier]: table = _TABLES[kind], the closed CatalogKind map
                {"id": resource_id},
            )
        ).first()
        if exists is not None:
            raise CatalogOwnershipUnavailable
    if state.held and (owner_scope is not None or owners.get(resource_id) is not None):
        raise CatalogOwnershipInactive


async def catalog_owners(
    session: AsyncSession, kind: CatalogKind, resource_ids: list[str]
) -> dict[str, ScopeRef | None]:
    """Resolve every ID in one read; absent/invalid/conflicting owners are omitted.

    Read the stored owner even when the caller cached metadata. A process-local
    cache cannot establish that another process has not classified a definition.
    """
    if not isinstance(resource_ids, list) or any(not isinstance(resource_id, str) for resource_id in resource_ids):
        raise ValueError("Catalog resource IDs must be a list of strings.")
    if not resource_ids:
        return {}
    table = _TABLES[kind]
    # A JSONB scalar bind avoids cold UUID-array codec metadata round trips.
    # Keep every ID bound and cast by PostgreSQL in this one batched read.
    result = await session.execute(
        text(f"""
            SELECT c.id::text AS id, c.owner_scope,
                COALESCE(jsonb_agg(DISTINCT jsonb_build_object(
                    'provider', b.provider,
                    'scope_type', b.binding_document->'scoped_creation_scope_type',
                    'scope_id', b.binding_document->'scoped_creation_scope_id'
                )) FILTER (WHERE b.resource_id IS NOT NULL), '[]'::jsonb) AS receipts
            FROM {table} c
            LEFT JOIN scoped_resource_bindings b
              ON b.resource_id = c.id::text AND b.resource_type = :kind
             AND b.binding_document @> '{{"scoped_creation": true}}'::jsonb
            WHERE c.id IN (SELECT value::uuid FROM jsonb_array_elements_text(:ids))
            GROUP BY c.id, c.owner_scope
        """).bindparams(  # noqa: S608  # QRY-5[fixed-identifier]: table is looked up from the closed _TABLES map; IDs bound
            bindparam("ids", type_=JSONB)
        ),
        {"kind": kind, "ids": resource_ids},
    )
    owners: dict[str, ScopeRef | None] = {}
    for row in result.mappings().all():
        try:
            stored = ScopeRef.model_validate(row["owner_scope"]) if row["owner_scope"] is not None else None
            receipts = [ScopeRef.model_validate(value) for value in row["receipts"]]
        except ValidationError:
            continue
        owner = stored if stored is not None else receipts[0] if receipts else None
        if any(receipt != owner for receipt in receipts):
            continue
        owners[row["id"]] = owner
    return owners
