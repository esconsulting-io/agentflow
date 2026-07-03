"""Workflow simulation execution guards."""

from __future__ import annotations

from typing import Any

from framework.database.base import WORKFLOW_CHAT_ORIGIN_TYPE
from framework.exceptions import ToolExecutionError

WORKFLOW_SIMULATION_SIDE_EFFECT_BLOCKED = "WORKFLOW_SIMULATION_SIDE_EFFECT_BLOCKED"


def is_simulated_workflow_request_context(request_context: Any) -> bool:
    return (
        getattr(request_context, "simulate", False) is True
        and getattr(request_context, "origin_type", None) == WORKFLOW_CHAT_ORIGIN_TYPE
    )


def is_workflow_simulation_safe(executable: Any) -> bool:
    return getattr(executable, "simulation_safe", False) is True


def simulated_workflow_side_effect_error(
    *,
    executable_name: str,
    call_id: str | None,
    executable_kind: str,
    requires_approval: bool = False,
) -> ToolExecutionError:
    display_kind = executable_kind.replace("_", " ").title()
    return ToolExecutionError(
        message=(
            f"{display_kind} '{executable_name}' is disabled during workflow simulation because it can mutate "
            "external systems. Create a draft artifact or describe the intended action instead."
        ),
        tool_name=executable_name,
        execution_id=call_id,
        is_retryable=False,
        error_type=WORKFLOW_SIMULATION_SIDE_EFFECT_BLOCKED,
        details={
            "origin_type": WORKFLOW_CHAT_ORIGIN_TYPE,
            "simulate": True,
            "executable_kind": executable_kind,
            "requires_approval": requires_approval,
        },
    )
