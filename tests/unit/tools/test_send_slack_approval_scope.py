"""Production-regression coverage for Slack send tools under approval.

LLM Obs (14d): send_slack_dm failed mostly with
``Token ... current_conversation_id ... was created in a different Context``
after multi-minute hangs across the approval wait — the same Tool.run scope
bug fixed for create_linear_issue. These tests pin that send_slack_dm /
send_slack_message release runtime scope while waiting for approval so a
reintroduced hold fails here before prod.
"""

from __future__ import annotations

import contextlib
import json

import pytest

from framework.context.tool_context import clear_context
from framework.models.executable import EventType
from framework.services.approval_manager import get_approval_manager
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.slack import slack_tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

APPROVAL_TEST_USER_ID = canonical_test_user_id("tester")


@pytest.fixture(autouse=True)
def approval_context():
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="test-tenant", user_id=APPROVAL_TEST_USER_ID)
    try:
        yield
    finally:
        clear_context()


async def _assert_runtime_scope_released_during_approval(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tool,
    input_payload: dict,
) -> None:
    import framework.tools.tool as tool_mod

    depth = {"n": 0}
    real_scope = tool_mod.tool_runtime_scope

    @contextlib.contextmanager
    def tracking_scope(runtime):
        depth["n"] += 1
        try:
            with real_scope(runtime):
                yield
        finally:
            depth["n"] -= 1

    monkeypatch.setattr(tool_mod, "tool_runtime_scope", tracking_scope)

    agen = tool.run(
        runtime=build_tool_runtime_context(call_id=f"scope_{tool.name}"),
        input=json.dumps(input_payload),
        stream=True,
        verbose=False,
    )

    approval_event = None
    async for ev in agen:
        if ev.type == EventType.APPROVAL_REQUIRED:
            approval_event = ev
            break

    assert approval_event is not None, f"{tool.name} must require approval"
    assert depth["n"] == 0, (
        f"{tool.name} held tool_runtime_scope across approval wait — "
        "reintroduces ContextVar cross-Context reset failures"
    )

    mgr = get_approval_manager()
    req_id = approval_event.content.get("id") or approval_event.content.get("request_id")
    await mgr.cancel_approval(req_id, reason="cleanup", canceller_id=APPROVAL_TEST_USER_ID)
    with contextlib.suppress(Exception):
        async for _event in agen:
            pass


async def test_send_slack_dm_releases_runtime_scope_during_approval(monkeypatch: pytest.MonkeyPatch):
    """Prod: ContextVar Token reset across approval wait after long hang."""
    await _assert_runtime_scope_released_during_approval(
        monkeypatch,
        tool=slack_tools.send_slack_dm.get(),
        input_payload={"user_id": "U12345678", "text": "hello"},
    )


async def test_send_slack_message_releases_runtime_scope_during_approval(monkeypatch: pytest.MonkeyPatch):
    """Same approval-wait ContextVar failure class as send_slack_dm."""
    await _assert_runtime_scope_released_during_approval(
        monkeypatch,
        tool=slack_tools.send_slack_message.get(),
        input_payload={"channel_id": "C12345678", "text": "hello"},
    )
