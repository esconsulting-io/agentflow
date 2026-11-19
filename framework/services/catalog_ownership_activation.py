"""Operator-only activation; a receipt attests drain but cannot prove cloud state."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    ValidationError,
    model_validator,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.plugins.contracts import ScopeWriteRequest
from framework.services.catalog_ownership import CatalogKind, catalog_owners
from framework.services.scope_lifecycle import validate_scope_writes_in_session

Identifier = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$")
]
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class CatalogOwnershipError(RuntimeError):
    code = "catalog_ownership_activation_unavailable"
    status = 503


class CatalogOwnershipInactive(CatalogOwnershipError):
    code = "catalog_ownership_inactive"
    status = 409

    def __init__(self):
        super().__init__("Scoped resource saving is not activated for this tenant.")


class CatalogOwnershipActivationUnavailable(CatalogOwnershipError):
    def __init__(self):
        super().__init__("Catalog ownership activation is unavailable.")


class CatalogOwnershipActivationInvalid(ValueError):
    pass


class _ReceiptModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class DrainRole(_ReceiptModel):
    role: Identifier
    source_sha: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{40}$")]
    image_digest: Annotated[str, StringConstraints(strict=True, pattern=r"^sha256:[0-9a-f]{64}$")]
    reader_capability: Literal["catalog_owner_v1"]
    running_tasks: list[Identifier] = Field(max_length=4096)
    pending_tasks: list[Identifier] = Field(max_length=4096)
    old_tasks: list[Identifier] = Field(max_length=0)
    stopped_and_disabled: StrictBool

    @model_validator(mode="after")
    def complete(self):
        if self.stopped_and_disabled and (self.running_tasks or self.pending_tasks):
            raise ValueError("Stopped roles cannot have tasks")
        if not self.stopped_and_disabled and not self.running_tasks:
            raise ValueError("Serving roles require a running compatible task")
        if len(set(self.running_tasks + self.pending_tasks)) != len(self.running_tasks + self.pending_tasks):
            raise ValueError("Task identities must be unique")
        return self


class DrainReceipt(_ReceiptModel):
    contract_version: Annotated[StrictInt, Field(ge=1, le=1)]
    tenant: Identifier
    observed_at: Annotated[str, StringConstraints(strict=True, max_length=40)]
    inventory_complete: StrictBool
    required_roles: list[Identifier] = Field(min_length=1, max_length=256)
    roles: list[DrainRole] = Field(min_length=1, max_length=256)
    old_inflight_requests: Annotated[StrictInt, Field(ge=0, le=0)]
    old_queued_saves: Annotated[StrictInt, Field(ge=0, le=0)]
    old_queued_receipt_mutations: Annotated[StrictInt, Field(ge=0, le=0)]
    old_launch_paths_disabled: StrictBool
    scoped_creation_ingress_frozen: StrictBool
    legacy_receipt_mutations_frozen: StrictBool
    external_approval_reference: Identifier

    @model_validator(mode="after")
    def exact_inventory(self):
        if not (
            self.inventory_complete
            and self.old_launch_paths_disabled
            and self.scoped_creation_ingress_frozen
            and self.legacy_receipt_mutations_frozen
        ):
            raise ValueError("Incomplete drain attestation")
        roles = [role.role for role in self.roles]
        if len(set(self.required_roles)) != len(self.required_roles) or len(set(roles)) != len(roles):
            raise ValueError("Role identities must be unique")
        if set(roles) != set(self.required_roles):
            raise ValueError("Role inventory is incomplete")
        return self

    def verify(self, tenant: str, now: datetime) -> None:
        try:
            if not self.observed_at.endswith("Z"):
                raise ValueError
            observed = datetime.fromisoformat(self.observed_at.replace("Z", "+00:00"))
        except ValueError:
            raise CatalogOwnershipActivationInvalid("Drain receipt timestamp must be UTC.") from None
        if self.tenant != tenant or not timedelta(0) <= now - observed <= timedelta(minutes=15):
            raise CatalogOwnershipActivationInvalid("Drain receipt tenant or freshness does not match.")


def parse_drain_receipt(raw: bytes, digest: str | None) -> DrainReceipt:
    if type(raw) is not bytes:
        raise CatalogOwnershipActivationInvalid("Drain receipt must contain immutable raw bytes.")
    if type(digest) is not str or len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != digest:
        raise CatalogOwnershipActivationInvalid("Drain receipt size or digest does not match.")
    try:
        return DrainReceipt.model_validate_json(raw)
    except ValidationError:
        # Never echo an unexpected token/credential field or its value.
        raise CatalogOwnershipActivationInvalid("Drain receipt violates the approved metadata contract.") from None


async def _locked_catalog_owner_write_state(session: AsyncSession) -> Literal["inactive", "active"]:
    try:
        row = (
            await session.execute(text("SELECT state FROM catalog_ownership_activation WHERE id=1 FOR SHARE"))
        ).first()
    except DBAPIError as exc:
        # Keep service-first CLI/bootstrap imports independent of database package initialization.
        from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate

        if sqlstate(exc) != PG_UNDEFINED_TABLE:
            raise
        raise CatalogOwnershipActivationUnavailable from exc
    if row is None or row.state not in {"inactive", "active"}:
        raise CatalogOwnershipActivationUnavailable
    return row.state


async def require_catalog_owner_writes(session: AsyncSession) -> None:
    if await _locked_catalog_owner_write_state(session) != "active":
        raise CatalogOwnershipInactive


async def guard_owned_catalog_write(session: AsyncSession, kind: CatalogKind, resource_id: str) -> None:
    # Lock before resolving ownership: an absent/unowned upsert can conflict
    # with a concurrent scoped insert. Deactivation must wait for that entire
    # transaction, including ON CONFLICT and support-file replacement.
    state = await _locked_catalog_owner_write_state(session)
    owners = await catalog_owners(session, kind, [resource_id])
    if resource_id not in owners:
        table = "skills" if kind == "skill" else "artifacts"
        exists = (
            await session.execute(text(f"SELECT 1 FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource_id})
        ).first()
        if exists is not None:
            raise CatalogOwnershipActivationUnavailable
        return
    if owners[resource_id] is not None and state != "active":
        raise CatalogOwnershipInactive


async def change_catalog_ownership_activation(
    session: AsyncSession,
    *,
    tenant: str,
    expected_revision: int | None = None,
    receipt_raw: bytes | None = None,
    receipt_sha256: str | None = None,
    deactivate: bool = False,
    apply: bool = False,
) -> dict:
    """One atomic operator action; callers own transaction and all authorization.

    The digest covers the exact operator file bytes, not canonicalized JSON.
    No live infrastructure proof is inferred from a well-formed receipt.
    Backfilled owners retain provider guards in the caller's transaction.
    """
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise CatalogOwnershipActivationInvalid("Activation revision must be a non-negative integer.")
    if (deactivate and receipt_raw is not None) or (
        apply and (expected_revision is None or (not deactivate and receipt_raw is None))
    ):
        raise CatalogOwnershipActivationInvalid(
            "Apply requires an exact revision and activation receipt or deactivation."
        )
    # Own both hash validation and a fresh parsed payload at the atomic boundary.
    # Immutable bytes cannot diverge from a caller-mutated parsed model while waiting.
    receipt = parse_drain_receipt(receipt_raw, receipt_sha256) if receipt_raw is not None else None
    state = (
        (
            await session.execute(
                text(
                    "SELECT state,revision,receipt_sha256 FROM catalog_ownership_activation WHERE id=1"
                    + (" FOR UPDATE" if apply else "")
                )
            )
        )
        .mappings()
        .first()
    )
    if state is None or (expected_revision is not None and state["revision"] != expected_revision):
        raise CatalogOwnershipActivationInvalid("Catalog activation revision does not match.")
    if receipt is not None:
        # Deliberately after the lock: an arbitrary wait cannot extend validity.
        receipt.verify(tenant, datetime.now(timezone.utc))
    counts = {}
    resolved = {}
    if not deactivate:
        for kind, table in (("skill", "skills"), ("artifact_type", "artifacts")):
            rows = (
                (
                    await session.execute(
                        text(
                            f"SELECT id::text AS id, owner_scope IS NULL AS needs_backfill FROM {table}"
                            + (" FOR UPDATE" if apply else "")
                        )
                    )
                )
                .mappings()
                .all()
            )
            ids = [row["id"] for row in rows]
            owners = await catalog_owners(session, kind, ids)
            if len(owners) != len(ids):
                raise CatalogOwnershipActivationInvalid("Catalog contains conflicting or malformed ownership receipts.")
            resolved[table] = {row["id"]: owners[row["id"]] for row in rows if row["needs_backfill"]}
            counts[table] = sum(owner is not None for owner in owners.values())
    report = {
        "applied": apply,
        "state": "inactive" if deactivate else "active",
        "revision": state["revision"] + int(apply),
        "owned_definitions": counts,
    }
    if not apply:
        return report
    requests = [
        ScopeWriteRequest(scope=owner) for owners in resolved.values() for owner in owners.values() if owner is not None
    ]
    if requests:
        await validate_scope_writes_in_session(session, requests)
    for table, owners in resolved.items():
        values = [
            {"id": id, "owner": json.dumps(owner.model_dump())} for id, owner in owners.items() if owner is not None
        ]
        if values:
            await session.execute(
                text(
                    f"UPDATE {table} SET owner_scope=CAST(:owner AS jsonb) "
                    "WHERE id=CAST(:id AS uuid) AND owner_scope IS NULL"
                ),
                values,
            )
    if deactivate:
        await session.execute(
            text("UPDATE catalog_ownership_activation SET state='inactive',revision=revision+1 WHERE id=1")
        )
    else:
        if receipt_sha256 is None or receipt is None:
            raise CatalogOwnershipActivationInvalid("Activation requires a validated receipt digest.")
        await session.execute(
            text(
                "UPDATE catalog_ownership_activation SET state='active',revision=revision+1,"
                "receipt=CAST(:receipt AS jsonb),"
                "receipt_sha256=:digest,activated_at=CURRENT_TIMESTAMP WHERE id=1"
            ),
            {"receipt": receipt.model_dump_json(), "digest": receipt_sha256},
        )
    return report
