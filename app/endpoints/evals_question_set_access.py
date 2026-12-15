"""Who may change an evaluation question set."""

from __future__ import annotations

from typing import cast

from app.api_errors import ApiError
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.error_codes import ErrorCode
from framework.evals.run_records import EvaluationQuestionSetRecord
from framework.evaluation_runs.evaluation_run_service import EvaluationRunService


async def require_question_set_editor(
    question_set_id: str, current_user: AuthenticatedPrincipal
) -> EvaluationQuestionSetRecord:
    """Allow a question set's creator or a tenant admin to edit or delete it; every user may read it."""
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND,
            f"Evaluation question set '{question_set_id}' was not found",
        )
    if cast(str, question_set.owner_user_id) != current_user.user_id:
        detail = "Only a question set's creator or a tenant admin may change it."
        if not await is_tenant_admin_principal(current_user, detail=detail):
            raise ApiError(403, ErrorCode.EVALUATION_QUESTION_SET_DENIED, detail)
    return question_set
