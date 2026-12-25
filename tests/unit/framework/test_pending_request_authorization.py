import asyncio

import pytest

from agentflow_core.chat_runs.question_manager import QuestionManager
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalStatus,
)
from agentflow_core.models.question_models import (
    QuestionItem,
    QuestionOption,
    QuestionPermissionError,
    QuestionRequest,
    QuestionResponse,
)
from agentflow_core.tools.approval_manager import ApprovalManager


@pytest.fixture(autouse=True)
def request_tenant():
    previous = get_current_tenant()
    set_current_tenant("tenant-a")
    try:
        yield
    finally:
        set_current_tenant(previous)


def _build_question_request(user_id: str) -> QuestionRequest:
    return QuestionRequest(
        tool_name="ask_question",
        user_id=user_id,
        questions=[
            QuestionItem(
                id="q1",
                prompt="Choose one",
                options=[
                    QuestionOption(id="a", label="A"),
                    QuestionOption(id="b", label="B"),
                ],
            )
        ],
    )


@pytest.mark.protected_behavior("security-0447")
async def test_approval_manager_blocks_non_owner_response():
    manager = ApprovalManager()
    request = ApprovalRequest(
        tool_id="tool_test",
        tool_name="restricted_tool",
        arguments={"x": 1},
        user_id="owner_user",
    )
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = "tenant-a"
    manager.response_futures[request.id] = future

    with pytest.raises(ApprovalPermissionError):
        await manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="other_user",
        )

    assert not future.done()


@pytest.mark.protected_behavior("security-0448")
def test_approval_request_defaults_match_runtime_contract():
    request = ApprovalRequest(
        tool_id="tool_test",
        tool_name="restricted_tool",
        arguments={"x": 1},
    )

    assert request.status == ApprovalStatus.PENDING
    assert request.timestamp.tzinfo is not None
    assert request.timeout_seconds is None
    assert request.expires_at is None
    assert request.is_expired() is False
    assert request.time_remaining() is None


@pytest.mark.protected_behavior("security-0450")
async def test_question_manager_blocks_non_owner_response():
    manager = QuestionManager()
    request = _build_question_request(user_id="owner_user")
    future = manager.register_request(request, timeout_seconds=30)

    try:
        with pytest.raises(QuestionPermissionError):
            await manager.respond_to_question(
                request_id=request.id,
                responder="other_user",
                answers={"q1": "a"},
            )

        assert not future.done()
    finally:
        await manager.cancel_request(request.id)


@pytest.mark.protected_behavior("security-0446")
async def test_approval_manager_allows_owner_response():
    manager = ApprovalManager()
    request = ApprovalRequest(
        tool_id="tool_test",
        tool_name="restricted_tool",
        arguments={"x": 1},
        user_id="owner_user",
    )
    future = asyncio.get_running_loop().create_future()
    manager.pending_requests[request.id] = request
    manager.request_tenants[request.id] = "tenant-a"
    manager.response_futures[request.id] = future

    success = await manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="owner_user",
    )

    assert success == ApprovalDecisionOutcome.APPLIED
    assert future.done()
    assert future.result().approver == "owner_user"


@pytest.mark.protected_behavior("security-0449")
async def test_question_manager_allows_owner_response():
    manager = QuestionManager()
    request = _build_question_request(user_id="owner_user")
    future = manager.register_request(request, timeout_seconds=30)

    success = await manager.respond_to_question(
        request_id=request.id,
        responder="owner_user",
        answers={"q1": "a"},
    )

    assert success is True
    assert future.done()
    response = future.result()
    assert isinstance(response, QuestionResponse)
    assert response.responder == "owner_user"
    assert response.answers == {"q1": "a"}
