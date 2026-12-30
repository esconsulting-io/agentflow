"""Question set and environment routes for evaluations."""

from __future__ import annotations

from datetime import datetime
from functools import partial
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, Path, Query, Response

from agentflow_core.agent_lab.evaluation_dataset_sources import DatasetSourceChanged
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import HUMAN_USER, authorize
from agentflow_core.app.endpoints.eval_environment_responses import (
    EvaluationEnvironmentListResponse,
    EvaluationEnvironmentResponse,
)
from agentflow_core.app.endpoints.eval_question_set_listing import (
    evaluation_page_context,
    list_evaluation_question_sets,
)
from agentflow_core.app.endpoints.eval_question_sets import (
    EvaluationQuestionSetItemRequest,
    EvaluationQuestionSetListResponse,
    EvaluationQuestionSetPageResponse,
    EvaluationQuestionSetReplaceRequest,
    EvaluationQuestionSetRequest,
    EvaluationQuestionSetResponse,
    evaluation_question_set_response,
    question_set_input,
)
from agentflow_core.app.endpoints.eval_tool_behavior import validate_question_tool_mocks
from agentflow_core.app.endpoints.evals_question_set_access import require_question_set_editor
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.dispatcher import eval_environment_live_tools, eval_environment_mocked_tools
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.question_set_persistence import (
    EvaluationQuestionSetCreateConflictError,
    EvaluationQuestionSetCreateGoneError,
)
from agentflow_core.evals.question_sets import find_packaged_question_set
from agentflow_core.evals.reference import eval_environment_reference_datetime, eval_environment_timezone
from agentflow_core.evaluation_runs.evaluation_run_service import (
    EvaluationQuestionSetConflictError,
    EvaluationRunService,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_timestamptz_cursor, encode_timestamp_cursor

router = APIRouter()

# User-only route gates (rulebook SEC-2), each keeping the message the route refused machines with.
_user_only = partial(authorize, HUMAN_USER, principal=Depends(get_current_principal))
_QUESTION_SET_USER = _user_only(detail="Evaluation question sets require a user principal.")
_IDEMPOTENCY_KEY_PADDED = "Idempotency-Key must not include surrounding whitespace."
_QUESTION_SET_CREATE_DELETED = "The question set created with this key was deleted."


@router.post(
    "/question-sets",
    response_model=EvaluationQuestionSetResponse,
    status_code=201,
    responses=api_error_responses(400, 409, 410),
)
async def create_evaluation_question_set(
    request: EvaluationQuestionSetRequest,
    current_user: Annotated[AuthenticatedPrincipal, _QUESTION_SET_USER],
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=128,
            description="An optional create key scoped to the caller. Reuse it to recover the same saved set.",
        ),
    ] = None,
) -> EvaluationQuestionSetResponse:
    if idempotency_key is not None and idempotency_key != idempotency_key.strip():
        raise ApiError(400, ErrorCode.INVALID_IDEMPOTENCY_KEY, _IDEMPOTENCY_KEY_PADDED)
    input_data = question_set_input(request)
    try:
        question_set_id = None
        if idempotency_key is not None:
            question_set_id = await EvaluationRunService.replay_question_set_create(
                owner_user_id=current_user.user_id, question_set=input_data, idempotency_key=idempotency_key
            )
        if question_set_id is None:
            environment_names = {
                request.eval_environment,
                *(question.eval_environment for question in request.questions),
            }
            for environment in sorted(name for name in environment_names if name is not None):
                if eval_environment_registry.get(environment) is None:
                    raise ApiError(422, ErrorCode.INVALID_EVAL_ENVIRONMENT, f"Unknown eval environment: {environment}")
            await validate_question_tool_mocks(request.questions)
            question_set_id = await EvaluationRunService.create_question_set(
                owner_user_id=current_user.user_id, question_set=input_data, idempotency_key=idempotency_key
            )
    except EvaluationQuestionSetCreateConflictError as exc:
        conflict = {"question_set_id": exc.question_set_id}
        raise ApiError(409, ErrorCode.QUESTION_SET_IDEMPOTENCY_CONFLICT, str(exc), conflict) from exc
    except EvaluationQuestionSetCreateGoneError as exc:
        raise ApiError(410, ErrorCode.QUESTION_SET_CREATE_DELETED, _QUESTION_SET_CREATE_DELETED) from exc
    except ValueError as exc:
        raise ApiError(422, ErrorCode.EVALUATION_CONFIG_INVALID, str(exc)) from exc
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        if idempotency_key is not None:
            raise ApiError(410, ErrorCode.QUESTION_SET_CREATE_DELETED, _QUESTION_SET_CREATE_DELETED)
        raise RuntimeError(f"Evaluation question set '{question_set_id}' disappeared after creation")
    return evaluation_question_set_response(question_set)


router.add_api_route(
    "/question-sets", list_evaluation_question_sets, methods=["GET"], response_model=EvaluationQuestionSetListResponse
)


@router.get("/environments", response_model=EvaluationEnvironmentListResponse)
async def list_evaluation_environments(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationEnvironmentListResponse:
    require_user_principal(current_user, detail="Evaluation environments require a user principal.")
    names = list(eval_environment_registry.names())
    return EvaluationEnvironmentListResponse(
        eval_environments=names,
        environments=[
            EvaluationEnvironmentResponse(
                name=name,
                reference_datetime=eval_environment_reference_datetime(name),
                reference_timezone=eval_environment_timezone(name),
                mocked_tools=eval_environment_mocked_tools(name),
                live_tools=eval_environment_live_tools(name),
            )
            for name in names
        ],
    )


@router.get("/question-sets/page", response_model=EvaluationQuestionSetPageResponse)
async def page_saved_evaluation_question_sets(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetPageResponse:
    """Page saved sets in immutable creation order, independently of packaged read-only content."""
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    context = evaluation_page_context(current_user, "saved-evaluation-question-sets")
    try:
        after = decode_timestamptz_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc
    items = await EvaluationRunService.page_question_sets(limit=limit + 1, after=after)
    next_cursor = None
    if len(items) > limit:
        anchor = items[limit - 1]
        next_cursor = encode_timestamp_cursor(
            cast(datetime, anchor.created_at), cast(str, anchor.id), context=context, field="created_at"
        )
    return EvaluationQuestionSetPageResponse(
        items=[evaluation_question_set_response(item) for item in items[:limit]], next_cursor=next_cursor
    )


@router.get("/question-sets/{question_set_id}", response_model=EvaluationQuestionSetResponse)
async def get_evaluation_question_set(
    question_set_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetResponse:
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    packaged_question_set = find_packaged_question_set(question_set_id)
    if packaged_question_set is not None:
        return evaluation_question_set_response(packaged_question_set)
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND,
            f"Evaluation question set '{question_set_id}' was not found",
        )
    return evaluation_question_set_response(question_set)


@router.put("/question-sets/{question_set_id}", response_model=EvaluationQuestionSetResponse)
async def replace_evaluation_question_set(
    request: EvaluationQuestionSetReplaceRequest,
    question_set_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, _QUESTION_SET_USER],
) -> EvaluationQuestionSetResponse:
    await require_question_set_editor(question_set_id, current_user)
    await validate_question_tool_mocks(request.questions)
    try:
        replaced = await EvaluationRunService.replace_question_set(
            question_set_id=question_set_id,
            question_set=question_set_input(request),
            expected_updated_at=request.expected_updated_at,
        )
    except EvaluationQuestionSetConflictError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_QUESTION_SET_CONFLICT, str(exc)) from exc
    if replaced is None:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND,
            f"Evaluation question set '{question_set_id}' was not found",
        )
    return evaluation_question_set_response(replaced)


@router.put("/question-sets/{question_set_id}/questions/{item_id}", response_model=EvaluationQuestionSetResponse)
async def save_evaluation_question_set_item(
    request: EvaluationQuestionSetItemRequest,
    question_set_id: Annotated[str, Path(min_length=1, max_length=255)],
    item_id: Annotated[str, Path(pattern=r"^question_set_item_(?:[0-9a-f]{24}|[0-9a-f]{32})$")],
    current_user: Annotated[AuthenticatedPrincipal, _QUESTION_SET_USER],
) -> EvaluationQuestionSetResponse:
    current = await require_question_set_editor(question_set_id, current_user)
    if request.source is not None:
        await require_tenant_admin_principal(
            current_user, detail="Tenant admin permission required to copy evaluation questions"
        )
    if cast(datetime, current.updated_at) != request.expected_updated_at:
        raise ApiError(
            409, ErrorCode.EVALUATION_QUESTION_SET_CONFLICT, "The question set changed. Reload it before saving."
        )
    saved = next((item for item in current.questions if item.id == item_id), None)
    if (saved is None) != request.create:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_QUESTION_VERSION_CONFLICT,
            "The question is no longer at the expected saved version.",
        )
    environment = request.question.eval_environment
    if (
        environment is not None
        and (saved is None or environment != saved.eval_environment)
        and eval_environment_registry.get(environment) is None
    ):
        raise ApiError(422, ErrorCode.EVALUATION_ENVIRONMENT_INVALID, "Choose a registered evaluation environment.")
    if saved is None or saved.tool_mocks != [mock.model_dump(mode="json") for mock in request.question.tool_mocks]:
        await validate_question_tool_mocks([request.question])
    try:
        result = await EvaluationRunService.save_question_set_item(
            question_set_id=question_set_id,
            item_id=item_id,
            question=request.question,
            expected_updated_at=request.expected_updated_at,
            create=request.create,
            **(
                {"source": request.source, "source_user_id": current_user.user_id} if request.source is not None else {}
            ),
        )
    except ConversationAccessDenied as exc:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Source conversation not found") from exc
    except DatasetSourceChanged as exc:
        raise ApiError(409, ErrorCode.EVALUATION_SOURCE_CHANGED, str(exc)) from exc
    except EvaluationQuestionSetConflictError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_QUESTION_SET_CONFLICT, str(exc)) from exc
    if result is None:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND,
            f"Evaluation question set '{question_set_id}' was not found",
        )
    return evaluation_question_set_response(result)


@router.delete("/question-sets/{question_set_id}", status_code=204)
async def delete_evaluation_question_set(
    question_set_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _QUESTION_SET_USER,
) -> Response:
    await require_question_set_editor(question_set_id, current_user)
    deleted = await EvaluationRunService.delete_question_set(question_set_id=question_set_id)
    if not deleted:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND,
            f"Evaluation question set '{question_set_id}' was not found",
        )
    return Response(status_code=204)
