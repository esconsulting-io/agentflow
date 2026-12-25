"""The evaluation question-set listing: packaged sets first, then saved sets, paged by cursor."""

from datetime import datetime
import hashlib
import json
from typing import Any, cast

from fastapi import Depends, Query

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.eval_question_sets import (
    EvaluationQuestionSetListResponse,
    evaluation_question_set_response,
)
from agentflow_core.app.endpoints.principal_guards import require_user_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.question_sets import packaged_question_set_count, packaged_question_set_page
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import (
    decode_keyset_cursor,
    decode_timestamptz_cursor,
    encode_keyset_cursor,
    encode_timestamp_cursor,
)


def evaluation_page_context(principal: AuthenticatedPrincipal, listing: str) -> str:
    """Digest binding an evaluation listing cursor to its tenant, caller, runtime partition and listing."""
    return hashlib.sha256(
        json.dumps(
            [principal.tenant_name, principal.user_id, current_runtime_scope_partition(), listing],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


_PACKAGED_QUESTION_SET_ORDER = "packaged:asc"


def _question_set_list_position(cursor: str | None, *, context: str) -> int | tuple[datetime, str]:
    """A packaged-catalog index (packaged sets list first), or the last saved set's (updated_at, id)."""
    if cursor is None:
        return 0
    try:
        index = decode_keyset_cursor(cursor, context=context, order=_PACKAGED_QUESTION_SET_ORDER, fields=("index",))
    except ValueError:
        pass
    else:
        if not (index["index"].isascii() and index["index"].isdigit()):
            raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched listing cursor.")
        return int(index["index"])
    try:
        return decode_timestamptz_cursor(cursor, context=context, field="updated_at")
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc


async def list_evaluation_question_sets(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=0, description="Deprecated; use cursor-based pagination."),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetListResponse:
    """Packaged sets first, then saved sets by most recently updated."""
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    context = evaluation_page_context(current_user, "evaluation-question-sets")
    position = _question_set_list_position(cursor, context=context)
    packaged_count = packaged_question_set_count()
    question_sets: list[Any] = []
    after: tuple[datetime, str] | None = None
    if isinstance(position, int):
        packaged_index = min(position, packaged_count)
        question_sets = list(
            packaged_question_set_page(offset=packaged_index, limit=min(limit, packaged_count - packaged_index))
        )
    else:
        packaged_index, after = packaged_count, position
    next_cursor = None
    remaining = limit - len(question_sets)
    if remaining == 0 and packaged_index + limit < packaged_count:
        next_cursor = encode_keyset_cursor(
            {"index": str(packaged_index + limit)}, context=context, order=_PACKAGED_QUESTION_SET_ORDER
        )
        _, user_total = await EvaluationRunService.list_question_sets(limit=0)
    else:
        # One extra row tells whether a saved page follows; a full packaged page only peeks at the first saved set.
        saved, user_total = await EvaluationRunService.list_question_sets(limit=remaining + 1, after=after)
        question_sets.extend(saved[:remaining])
        if len(saved) > remaining:
            if remaining == 0:
                next_cursor = encode_keyset_cursor(
                    {"index": str(packaged_count)}, context=context, order=_PACKAGED_QUESTION_SET_ORDER
                )
            else:
                anchor = saved[remaining - 1]
                next_cursor = encode_timestamp_cursor(
                    cast(datetime, anchor.updated_at), cast(str, anchor.id), context=context, field="updated_at"
                )
    return EvaluationQuestionSetListResponse(
        question_sets=[evaluation_question_set_response(question_set) for question_set in question_sets],
        total=packaged_count + user_total,
        limit=limit,
        offset=0,
        has_more=next_cursor is not None,
        next_cursor=next_cursor,
    )
