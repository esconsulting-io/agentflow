"""An evaluation run's results, read live by the app with the viewer's own access."""

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.authored_content import AuthoredArtifactContent
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import EvaluationRun
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.evaluation_runs.skill_draft_preview_service import require_private_preview_access
from agentflow_core.utils.db_session import session_scope

RunId = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^\S+$")]


class EvaluationResultsContent(BaseModel):
    """The run the artifact shows; its numbers are read from the run, never stored here."""

    model_config = ConfigDict(extra="forbid")

    run_id: RunId = Field(description="The evaluation run's exact id.")


async def _require_readable_run(
    content: dict[str, Any], _previous: dict[str, Any] | None, _author: AuthoredArtifactContent
) -> dict[str, Any]:
    """Accept only a run of this workspace that the author may read, as the evaluation run routes decide."""
    run_id = content.get("run_id")
    if not isinstance(run_id, str):
        return content
    principal = get_auth_principal()
    if principal is None:
        raise AuthoredArtifactValidationError("Evaluation results are shown to a signed-in user only.")
    not_found = AuthoredArtifactValidationError(f"Evaluation run {run_id!r} was not found; use the exact run id.")
    async with session_scope(await get_database(), None) as session:
        if await session.scalar(select(EvaluationRun.id).where(EvaluationRun.id == run_id)) is None:
            raise not_found
    try:
        await require_private_preview_access(run_id, principal.user_id)
    except (ConversationAccessDenied, CatalogDraftError) as exc:
        raise not_found from exc
    return content


@artifact(
    name="evaluation_results",
    label="Evaluation results",
    icon="beaker",
    default_status="Ready",
    in_progress_status="Evaluating",
    supports_streaming=False,
    display_mode="inline",
    content_schema=EvaluationResultsContent,
    authored_content_preparer=_require_readable_run,
    description="An evaluation run's live results: each experiment's pass rate, cost and time beside the baseline. "
    "Show a run with it after it finishes and when presenting its results.",
    agent=["EvalImproverAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Evaluation results:** `<evaluation_results>{"run_id": "RUN_ID"}</evaluation_results>`, the run's exact id and
    nothing else. The app reads the run's numbers live; never retype them in a table of your own."""
    return {"title": "Evaluation results", "run_id": content.get("run_id")}
