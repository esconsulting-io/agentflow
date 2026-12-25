"""Postauthorization evidence for stopping one actual retained conversation run."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from agentflow_core.utils.principal_ref import PrincipalRef


class RetainedRunCancellationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    protocol: Literal["retained_run_v1"]
    run_id: str
    conversation_id: str
    message_id: str | None
    root_call_id: str | None
    agent_id: str | None
    tenant_id: str
    scope_partition_key: str | None
    actor: PrincipalRef
    execution_actor: PrincipalRef | None
    authority: Literal["owner", "tenant_admin"]
    stop_job_id: str | None
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"]
    confirmed: bool
    reason_code: (
        Literal[
            "CANONICAL_OWNER_UNAVAILABLE",
            "ROOT_SOURCE_UNAVAILABLE",
            "STOP_SOURCE_UNAVAILABLE",
            "STOP_OUTCOME_UNAVAILABLE",
            "DELIVERY_UNAVAILABLE",
            "CHILD_DRAIN_UNAVAILABLE",
        ]
        | None
    )
