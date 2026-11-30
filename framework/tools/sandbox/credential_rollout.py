"""Operator rollout attestation; its shape never establishes hosted adoption by itself."""

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, model_validator

Identifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=256, pattern=r"^\S(?:.*\S)?$")]


class RuntimeRole(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    role: Identifier
    runtime: Literal["deno", "sugarbun"]
    source_sha: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    image_digest: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    reader_capability: Literal["sandbox_raw_credentials_v1"] | None
    running_tasks: list[Identifier] = Field(max_length=4096)
    pending_tasks: list[Identifier] = Field(max_length=4096)
    old_tasks: list[Identifier] = Field(max_length=0)
    stopped_and_disabled: bool

    @model_validator(mode="after")
    def complete(self):
        tasks = self.running_tasks + self.pending_tasks
        if len(set(tasks)) != len(tasks) or (self.stopped_and_disabled and tasks):
            raise ValueError("Invalid serving task inventory")
        if not self.stopped_and_disabled and (not self.running_tasks or self.reader_capability is None):
            raise ValueError("Serving roles require compatible running tasks and the credential guard capability")
        return self


class RuntimeRolloutReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    contract_version: Annotated[StrictInt, Field(ge=1, le=1)]
    tenant: Identifier
    observed_at: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")]
    inventory_complete: StrictBool
    old_launch_paths_disabled: StrictBool
    old_inflight_executions: Annotated[StrictInt, Field(ge=0, le=0)]
    required_roles: list[Identifier] = Field(min_length=1, max_length=256)
    roles: list[RuntimeRole] = Field(min_length=1, max_length=256)
    external_approval_reference: Identifier

    @model_validator(mode="after")
    def exact_roles(self):
        if not self.inventory_complete or not self.old_launch_paths_disabled:
            raise ValueError("Serving runtime inventory or old launch-path retirement is incomplete")
        roles = [role.role for role in self.roles]
        if (
            len(set(roles)) != len(roles)
            or len(set(self.required_roles)) != len(self.required_roles)
            or set(roles) != set(self.required_roles)
        ):
            raise ValueError("Serving role inventory is incomplete or duplicated")
        return self

    def verify(self, tenant: str) -> None:
        observed = datetime.fromisoformat(self.observed_at)
        if self.tenant != tenant or not timedelta(0) <= datetime.now(timezone.utc) - observed <= timedelta(minutes=15):
            raise ValueError("Serving runtime receipt tenant or freshness does not match")


def parse_runtime_rollout(raw: bytes, expected_sha256: str) -> RuntimeRolloutReceipt:
    if type(raw) is not bytes or len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("Serving runtime receipt size or digest does not match")
    return RuntimeRolloutReceipt.model_validate_json(raw)
