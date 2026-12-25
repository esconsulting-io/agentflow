"""Observed cancellation of explicit durable client-request admissions."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.principal_ref import PrincipalRef


class PreparedClientRequestScope(BaseModel):
    """Server-inspected scope precondition; it confers no execution permission."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    protocol: Literal["durable_v1"]
    scope_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_call_id: str
    tenant_id: str
    scope_partition_key: str | None
    authorization_scope_path: tuple[ScopeRef, ...]
    execution_actor: PrincipalRef
    accepting_executions: bool


class ClientRequestCancellationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    protocol: Literal["durable_v1"]
    scope_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_call_id: str
    tenant_id: str
    scope_partition_key: str | None
    authorization_scope_path: tuple[ScopeRef, ...]
    actor: PrincipalRef
    execution_actor: PrincipalRef
    authority: Literal["owner", "tenant_admin"]
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"]
    confirmed: bool
    next_admission_id: str | None
