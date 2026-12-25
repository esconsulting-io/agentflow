"""Public identity contract for a one-shot event delivered to a delegated invocation."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from agentflow_core.execution.admitted_runtime_identity import AdmittedRuntimeIdentity
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.utils.validation import is_unpadded_str

ExactTaskId = Annotated[str, StringConstraints(min_length=1, max_length=255)]
BindingId = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]


class DelegatedExecutionTarget(BaseModel):
    """An opaque reference, never authority to inspect, deliver to, or stop a delegation."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: Literal["delegated_execution"]
    task_id: ExactTaskId
    binding_id: BindingId

    @field_validator("task_id")
    @classmethod
    def exact_task_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("task_id must be an exact identifier")
        return value


class DelegationEventConflict(ValueError):
    """The owned invocation cannot perform the requested one-shot transition."""


class DelegationEventState(DelegatedExecutionTarget):
    """Read-only observation; it never arms or resumes an external listener."""

    state: Literal["bound", "parked", "delivered", "expired", "cancelled"]
    job_status: Literal["queued", "processing", "completed", "failed", "cancelled"]
    accepts_event: bool
    deadline: datetime | None
    runtime_identity: AdmittedRuntimeIdentity
    execution_actor: PrincipalRef


class DelegationEventReceipt(DelegatedExecutionTarget):
    """Durable one-shot acceptance, distinct from the delegated task completing."""

    delivery_id: str
    duplicate: bool
    status: Literal["accepted", "delivered"]


class DelegationCancellationReceipt(DelegatedExecutionTarget):
    """Stop intent and observed drain, with actual actor and execution owner distinct."""

    tenant_id: str
    scope_partition_key: str | None
    actor: PrincipalRef
    execution_actor: PrincipalRef
    authority: Literal["owner", "tenant_admin"]
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"]
    confirmed: bool
