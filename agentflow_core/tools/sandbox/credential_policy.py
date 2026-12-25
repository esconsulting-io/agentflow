"""Source-bound raw credential admission and durable, non-secret workflow proof."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import copy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import tenant_context, tenant_write_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tools.sandbox.credential_inventory import TOOL_INVENTORY_QUERY, reviewed_inventory
from agentflow_core.tools.sandbox.credential_rollout import parse_runtime_rollout
from agentflow_core.utils.principal_ref import PrincipalRef

logger = get_logger()


class CredentialRetirementBlocked(ValueError):
    """A fixed, non-secret explanation of an unmet operator prerequisite."""


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def execution_contract_sha256(configuration: dict[str, Any], metadata: dict[str, Any]) -> str:
    return sha256(
        json.dumps({"configuration": configuration, "metadata": metadata}, sort_keys=True, separators=(",", ":"))
    )


@dataclass(frozen=True)
class SandboxSourceIdentity:
    tool_id: str
    source_sha256: str
    execution_contract_sha256: str

    @classmethod
    def capture(cls, tool_id: str, source: str, configuration: dict[str, Any], metadata: dict[str, Any]):
        return cls(tool_id, sha256(source), execution_contract_sha256(configuration, metadata))


async def _current_source(session: AsyncSession, identity: SandboxSourceIdentity) -> bool:
    row = (
        (
            await session.execute(
                text("""SELECT CASE WHEN function_code IS NOT NULL AND function_code<>''
            THEN encode(sha256(convert_to(function_code,'UTF8')),'hex')
            ELSE extra_metadata->>'module_sha256' END AS source_sha256,
            configuration, extra_metadata FROM tools WHERE id=CAST(:tool_id AS uuid)"""),
                {"tool_id": identity.tool_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return False
    return (
        row["source_sha256"] == identity.source_sha256
        and execution_contract_sha256(row["configuration"], row["extra_metadata"]) == identity.execution_contract_sha256
    )


async def _check_raw_credential_source(
    identity: SandboxSourceIdentity | None,
    *,
    tenant_id: str,
    tool_name: str,
    runtime: Literal["deno", "sugarbun"],
    record_export: bool,
) -> None:
    if identity is None:
        raise ToolError(
            "Only previously saved, source-verified tools may use legacy raw credentials",
            tool_name=tool_name,
            is_retryable=False,
            error_type="INTEGRATION_RAW_CREDENTIALS_RETIRED",
        )
    # Boundary: each admission check owns a short transaction; no connection is held across the credential lookup.
    async with tenant_write_scope(None) as session:
        policy = (
            (
                await session.execute(
                    text(
                        "SELECT retired_at,current_database() AS tenant "
                        "FROM sandbox_credential_policy WHERE singleton FOR SHARE"
                    )
                )
            )
            .mappings()
            .one()
        )
        if policy["tenant"] != tenant_id:
            raise ToolError(
                "Sandbox credential admission is bound to a different tenant",
                tool_name=tool_name,
                is_retryable=False,
                error_type="SANDBOX_TENANT_CONTEXT_MISMATCH",
            )
        granted = await session.scalar(
            text("SELECT EXISTS(SELECT 1 FROM sandbox_legacy_credential_grants WHERE tool_id=CAST(:tool_id AS uuid))"),
            {"tool_id": identity.tool_id},
        )
        if policy["retired_at"] is not None or not granted:
            raise ToolError(
                "Raw integration credentials are retired for this tool; use integration.client instead",
                tool_name=tool_name,
                is_retryable=False,
                error_type="INTEGRATION_RAW_CREDENTIALS_RETIRED",
            )
        if not await _current_source(session, identity):
            raise ToolError(
                "The saved tool source changed; reload its current revision before execution",
                tool_name=tool_name,
                is_retryable=False,
                error_type="SANDBOX_SOURCE_REVISION_CHANGED",
            )
        if record_export:
            await session.execute(
                text("""INSERT INTO sandbox_credential_workflow_proofs
                (tool_id,source_sha256,execution_contract_sha256,runtime,raw_access_observed)
                VALUES (CAST(:tool_id AS uuid),:source,:contract,:runtime,true)
                ON CONFLICT(tool_id,source_sha256,execution_contract_sha256,runtime)
                DO UPDATE SET raw_access_observed=true, updated_at=now()"""),
                {
                    "tool_id": identity.tool_id,
                    "source": identity.source_sha256,
                    "contract": identity.execution_contract_sha256,
                    "runtime": runtime,
                },
            )


@asynccontextmanager
async def raw_credential_admission(
    identity: SandboxSourceIdentity | None, *, tenant_id: str, tool_name: str, runtime: Literal["deno", "sugarbun"]
) -> AsyncIterator[None]:
    """Keep keys on the host until a final authoritative recheck; hold no DB connection across lookup."""
    principal = get_auth_principal()
    if principal is not None and principal.tenant_name != tenant_id:
        raise ToolError(
            "Sandbox credential admission is bound to a different tenant",
            tool_name=tool_name,
            is_retryable=False,
            error_type="SANDBOX_TENANT_CONTEXT_MISMATCH",
        )
    async with tenant_context(tenant_id):
        await _check_raw_credential_source(
            identity, tenant_id=tenant_id, tool_name=tool_name, runtime=runtime, record_export=False
        )
        yield
        await _check_raw_credential_source(
            identity, tenant_id=tenant_id, tool_name=tool_name, runtime=runtime, record_export=True
        )


async def record_successful_workflow(
    identity: SandboxSourceIdentity, *, call_id: str, runtime: Literal["deno", "sugarbun"], tenant_id: str
) -> None:
    """A proof outage must not turn a completed side effect into a retryable execution failure."""
    principal = get_auth_principal()
    if principal is None or principal.tenant_name != tenant_id:
        return
    try:
        # Boundary: a proof failure is swallowed below, so it must never poison a caller's transaction.
        async with tenant_context(tenant_id), tenant_write_scope(None) as session:
            eligible = await session.scalar(
                text("""SELECT p.singleton FROM sandbox_credential_policy p
                JOIN sandbox_legacy_credential_grants g ON g.tool_id=CAST(:tool_id AS uuid)
                WHERE p.singleton AND p.retired_at IS NULL AND current_database()=:tenant FOR SHARE OF p"""),
                {"tool_id": identity.tool_id, "tenant": tenant_id},
            )
            if eligible is not True or not await _current_source(session, identity):
                return
            await session.execute(
                text("""INSERT INTO sandbox_credential_workflow_proofs
                (tool_id,source_sha256,execution_contract_sha256,runtime,last_success_call_id,last_actor_user_id)
                VALUES(CAST(:tool_id AS uuid),:source,:contract,:runtime,:call_id,:actor)
                ON CONFLICT(tool_id,source_sha256,execution_contract_sha256,runtime) DO UPDATE
                SET last_success_call_id=EXCLUDED.last_success_call_id,
                    last_actor_user_id=EXCLUDED.last_actor_user_id,updated_at=now()"""),
                {
                    "tool_id": identity.tool_id,
                    "source": identity.source_sha256,
                    "contract": identity.execution_contract_sha256,
                    "runtime": runtime,
                    "call_id": call_id,
                    "actor": principal.user_id,
                },
            )
    except Exception:  # noqa: BLE001 - completed side effects must not become execution retries.
        logger.warning(
            "Sandbox workflow completed without a credential retirement proof",
            event="sandbox.credential_proof_unavailable",
            data={"tool_id": identity.tool_id, "runtime": runtime},
            exc_info=True,
        )


async def retire_tenant_raw_credentials(
    *,
    tenant: str,
    inventory: dict[str, Any],
    manifest: dict[str, Any],
    runtime_rollout_raw: bytes,
    runtime_rollout_sha256: str,
) -> dict[str, Any]:
    """Privileged operator action: commit one exact reviewed tenant snapshot, never discover tenants."""
    inventory, manifest = copy.deepcopy(inventory), copy.deepcopy(manifest)

    try:
        rollout = parse_runtime_rollout(runtime_rollout_raw, runtime_rollout_sha256)
        rollout.verify(tenant)
    except ValueError:
        raise CredentialRetirementBlocked(
            "Serving-runtime receipt digest, schema, tenant or freshness is invalid"
        ) from None
    required_runtimes = {role.runtime for role in rollout.roles if not role.stopped_and_disabled}
    review = reviewed_inventory(inventory, manifest)
    if review.get("retirement_eligible_for_requested_tenant") is not True:
        raise CredentialRetirementBlocked("Credential retirement requires a complete exact-source owner review")
    expected_revision = inventory.get("credential_catalog_revision")
    if inventory.get("tenant") != tenant or type(expected_revision) is not int:
        raise CredentialRetirementBlocked("Credential retirement requires a migrated, revision-bound tenant inventory")
    # Boundary: the operator action enters the tenant and commits one reviewed snapshot on its own.
    async with tenant_context(tenant), tenant_write_scope(None) as session:
        if await session.scalar(text("SELECT current_database()")) != tenant:
            raise CredentialRetirementBlocked("Credential retirement connection does not match its requested tenant")
        policy = (
            (await session.execute(text("SELECT * FROM sandbox_credential_policy WHERE singleton FOR UPDATE")))
            .mappings()
            .one()
        )
        if policy["retired_at"] is not None:
            return {
                "retired": True,
                "already_retired": True,
                "inventory_sha256": policy["inventory_sha256"],
                "proof_sha256": policy["proof_sha256"],
            }
        try:
            rollout.verify(tenant)
        except ValueError:
            raise CredentialRetirementBlocked(
                "Serving-runtime receipt became stale while waiting for the tenant lock"
            ) from None
        if policy["catalog_revision"] != expected_revision:
            raise CredentialRetirementBlocked(
                "Saved tool catalog changed after inventory; refresh inventory and review"
            )
        rows = (await session.execute(text(TOOL_INVENTORY_QUERY))).mappings().all()
        reported = {tool["tool_id"]: tool for tool in inventory["tools"]}
        if {str(row["tool_id"]) for row in rows} != set(reported):
            raise CredentialRetirementBlocked("Credential inventory does not cover the current saved tool catalog")
        for row in rows:
            item = reported[str(row["tool_id"])]
            if (
                item["execution_contract_sha256"]
                != execution_contract_sha256(row["configuration"], row["extra_metadata"])
                or item["available"] != row["available"]
                or item["archived"] != (row["archived_at"] is not None)
                or item["active_assignments"] != row["active_assignments"]
            ):
                raise CredentialRetirementBlocked("Saved tool revision or assignment changed after inventory")
            if item["source_status"] != "host_managed_api":
                source_hash = (
                    sha256(row["function_code"]) if row["function_code"] else row["extra_metadata"].get("module_sha256")
                )
                if source_hash != item["source_sha256"]:
                    raise CredentialRetirementBlocked("Saved tool source changed after inventory")
        grants = set((await session.scalars(text("SELECT tool_id::text FROM sandbox_legacy_credential_grants"))).all())
        proofs = (await session.execute(text("SELECT * FROM sandbox_credential_workflow_proofs"))).mappings().all()
        by_source = {}
        for proof in proofs:
            key = str(proof["tool_id"]), proof["source_sha256"], proof["execution_contract_sha256"]
            by_source.setdefault(key, []).append(dict(proof))
        decisions = {item["tool_id"]: item["decision"] for item in manifest["tools"]}
        accepted = []
        for tool_id in sorted(grants & reported.keys()):
            item = reported[tool_id]
            if item["source_status"] == "host_managed_api" or decisions[tool_id] == "retired":
                continue
            matching = by_source.get((tool_id, item["source_sha256"], item["execution_contract_sha256"]), [])
            if any(proof["raw_access_observed"] for proof in matching) or not any(
                proof["last_success_call_id"] for proof in matching
            ):
                raise CredentialRetirementBlocked(
                    "Every retained legacy source needs a successful current workflow with no raw credential use"
                )
            proved_runtimes = {proof["runtime"] for proof in matching if proof["last_success_call_id"]}
            if not required_runtimes <= proved_runtimes:
                raise CredentialRetirementBlocked("Current workflow proof is missing for a serving sandbox runtime")
            accepted.extend(
                {
                    key: str(proof[key])
                    for key in (
                        "tool_id",
                        "source_sha256",
                        "execution_contract_sha256",
                        "runtime",
                        "last_success_call_id",
                        "last_actor_user_id",
                    )
                }
                for proof in matching
                if proof["last_success_call_id"]
            )
        accepted.sort(key=lambda proof: (proof["tool_id"], proof["runtime"]))
        proof_hash = sha256(json.dumps(accepted, sort_keys=True, separators=(",", ":")))
        result = {
            "retired": True,
            "inventory_sha256": inventory["inventory_sha256"],
            "review_sha256": review["review_manifest_sha256"],
            "proof_sha256": proof_hash,
            "runtime_rollout_sha256": runtime_rollout_sha256,
        }
        await session.execute(
            text("""UPDATE sandbox_credential_policy SET retired_at=now(), retirement_catalog_revision=catalog_revision,
            inventory_sha256=:inventory,review_sha256=:review,proof_sha256=:proof,
            reviewed_by_sha256=:reviewer,change_id_sha256=:change,runtime_rollout_sha256=:rollout WHERE singleton"""),
            {
                "inventory": result["inventory_sha256"],
                "review": result["review_sha256"],
                "proof": proof_hash,
                "reviewer": sha256(manifest["reviewed_by"]),
                "change": sha256(manifest["change_id"]),
                "rollout": runtime_rollout_sha256,
            },
        )
        actor = PrincipalRef(
            provider="agentflow-operator",
            issuer="agentflow://sandbox-retirement",
            subject="credential-cutover-cli",
            kind="service",
        )
        await record_audit_event_in_session(
            session,
            tenant_name=tenant,
            actor_user_id=actor.user_id,
            actor_principal_kind=actor.kind,
            action="sandbox.raw_credentials.retire",
            resource_type="sandbox_credential_policy",
            resource_id=tenant,
            before={"catalog_revision": expected_revision},
            after=result,
        )
        return result
