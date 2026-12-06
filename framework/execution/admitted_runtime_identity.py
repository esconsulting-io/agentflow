"""Server admission provenance for one invocation, never an authorization token."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, StrictInt, field_validator, model_validator

from framework.context import tool_context
from framework.execution.runtime_partition import current_runtime_scope_partition, verified_scope_path
from framework.execution.runtime_scope_keys import canonical_scope_partition
from framework.identity.principal import parse_canonical_principal_id
from framework.plugins.contracts import ScopeRef


class AdmittedRuntimeIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: StrictInt
    tenant_id: str
    principal_id: str
    root_call_id: str
    admitting_call_id: str
    scope_partition_key: str | None
    scope_path: tuple[ScopeRef, ...]

    @field_validator("tenant_id", "principal_id", "root_call_id", "admitting_call_id", "scope_partition_key")
    @classmethod
    def exact_identity(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("Admitted runtime identities must be exact nonempty strings")
        return value

    @model_validator(mode="after")
    def exact_scope(self) -> AdmittedRuntimeIdentity:

        if self.version != 1:
            raise ValueError("Unsupported admitted runtime identity version")
        parse_canonical_principal_id(self.principal_id)
        if len(self.scope_path) > 32 or any(
            not value or value != value.strip()
            for ref in self.scope_path
            for value in (ref.provider, ref.scope_type, ref.scope_id)
        ):
            raise ValueError("Admitted runtime path requires exact bounded scope references")
        if self.scope_path and len({ref.provider for ref in self.scope_path}) != 1:
            raise ValueError("An admitted identity requires one exact provider path")
        if self.scope_partition_key is not None:
            path = [
                {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id}
                for ref in self.scope_path
            ]
            if canonical_scope_partition(self.tenant_id, path) != self.scope_partition_key:
                raise ValueError("Admitted runtime path does not match its exact partition")
        return self

    @classmethod
    def from_payload(cls, payload: Any) -> AdmittedRuntimeIdentity:
        # Strict JSON validation accepts the path array as an immutable tuple.
        if not isinstance(payload, dict):
            raise ValueError("Admitted runtime identity must be a persisted JSON object")
        return cls.model_validate_json(json.dumps(payload, allow_nan=False))


def capture_admitted_runtime_identity(context: Any) -> AdmittedRuntimeIdentity | None:
    """Capture at a real root, or inherit through this exact parent claim.

    Legacy/unbound ordinary invocations do not acquire invented provenance
    or add correlation I/O. A native binding requires this provenance.
    """
    from framework.batch.job_store import (  # noqa: PLC0415  # LAYER-1: cycle via framework.batch.job_store
        current_job_claim,
        sub_agent_async_job_id,
    )
    from framework.services.conversation_root_turn_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.conversation_root_turn_service
        current_root_turn,
    )

    principal = tool_context.get_auth_principal()
    if principal is None or context.conversation_id is None:
        return None
    partition = current_runtime_scope_partition()
    claim = current_job_claim()
    if context.parent_call_id is not None:
        if (
            claim is None
            or claim.job_id != sub_agent_async_job_id(context.conversation_id, context.call_id)
            or claim.admitted_runtime_identity is None
        ):
            return None
        inherited = AdmittedRuntimeIdentity.from_payload(claim.admitted_runtime_identity)
        if (
            inherited.tenant_id != principal.tenant_name
            or inherited.principal_id != principal.user_id
            or inherited.root_call_id != context.root_call_id
            or inherited.scope_partition_key != partition
        ):
            raise PermissionError("Parent claim does not match its admitted runtime identity")
        return inherited.model_copy(update={"admitting_call_id": context.call_id})
    lease = current_root_turn()
    if lease is None:
        return None
    if principal.token_use == "internal_proxy":
        # A legacy root wake retains a conversation hash, not a verified
        # creating scope path. It cannot invent native admission authority.
        return None
    lease.check()
    if (
        lease.authority.conversation_id != context.conversation_id
        or lease.authority.tenant_name != principal.tenant_name
    ):
        raise PermissionError("Runtime identity capture requires the actual admitted conversation root")
    if context.root_call_id != context.call_id:
        raise PermissionError("Runtime identity capture requires the real root invocation")
    path = verified_scope_path(principal)
    return AdmittedRuntimeIdentity(
        version=1,
        tenant_id=principal.tenant_name,
        principal_id=principal.user_id,
        root_call_id=context.root_call_id,
        admitting_call_id=context.call_id,
        scope_partition_key=partition,
        scope_path=path,
    )
