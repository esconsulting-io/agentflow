"""Batch-worker entry point for evaluation-run jobs.

Evaluation runs drive the authenticated chat entry point, which the app layer owns.
The app layer registers the processor at startup, before any worker polls for jobs.
"""

from collections.abc import Awaitable
from typing import Any, Protocol

from agentflow_core.database.admission_retry import retrying_database_admission
from agentflow_core.utils.startup_slot import StartupSlot


class EvaluationRunJobProcessor(Protocol):
    def __call__(
        self,
        *,
        job_id: str,
        request_payload: dict[str, Any],
        budget_context: dict[str, Any] | None,
        tenant_id: str,
        user_id: str | None,
    ) -> Awaitable[None]: ...


evaluation_run_processor_slot: StartupSlot[EvaluationRunJobProcessor] = StartupSlot(
    missing="No evaluation-run job processor is registered; app startup registers it"
)


def register_evaluation_run_job_processor(processor: EvaluationRunJobProcessor) -> None:
    """Install the processor that executes claimed ``evaluation_run`` jobs."""
    evaluation_run_processor_slot.set(retrying_database_admission("evaluation_run")(processor))


def evaluation_run_job_processor() -> EvaluationRunJobProcessor:
    """Return the registered processor; raise when startup has not registered one."""
    return evaluation_run_processor_slot.get()
