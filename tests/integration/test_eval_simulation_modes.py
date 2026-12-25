"""Legacy fixture state survives extraction; generic fixtures have no implicit business mutations."""

import hashlib
import json

import pytest
import sqlalchemy as sa

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import EvaluationEnvironmentSession
from agentflow_core.evals import dispatcher
from agentflow_core.evals.actor import eval_actor_subject
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.judge_input import judge_context
from agentflow_core.extensions import (
    EvalEnvironmentContribution,
    EvalEnvironmentError,
    EvalEnvironmentInteractionOutcome,
)
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("mode", ["legacy_default", "generic_v1", "custom"])
async def test_persisted_fixture_mode_preserves_legacy_and_isolates_generic_simulation(
    processing_tenant, tmp_path, request: pytest.FixtureRequest, mode
):
    name = f"simulation_{mode}"
    root = tmp_path / name
    root.mkdir()
    raw = {
        "format_version": 2,
        "eval_environment": name,
        "live_tools": [],
        "initial_state": {},
        "interactions": [
            {
                "tool": "create_tasks",
                "arguments": {},
                "is_default": True,
                "access": "write",
                "result": {"created": [{"task_uuid": "task-1"}]},
                "data_updates": {"tasks": {}},
            },
            {"tool": "get_task", "arguments": {}, "is_default": True, "access": "read", "result": {"tasks": []}},
            {
                "tool": "get_account_information",
                "arguments": {},
                "match_arguments": {"account_id": "known"},
                "access": "read",
                "result": {"found": True},
            },
        ],
    }
    if mode == "custom":
        del raw["interactions"][0]["data_updates"]
    source = json.dumps(raw).encode()
    (root / "ENVIRONMENT.json").write_bytes(source)
    bad_read = False

    def custom(request):
        if request.tool_name == "create_tasks":
            title = request.arguments["tasks"][0]["name"]
            return EvalEnvironmentInteractionOutcome(
                result={"accepted": title}, state_updates={"objects": {"title": title}}
            )
        if request.tool_name == "get_task":
            return EvalEnvironmentInteractionOutcome(
                result={"custom_title": request.session_state["objects"]["title"]},
                state_updates={"illegal": True} if bad_read else {},
            )
        return None

    options = {} if mode == "legacy_default" else {"interaction_mode": "generic_v1"}
    if mode == "custom":
        options["interaction_handler"] = custom
    saved_environments = eval_environment_registry.snapshot()
    request.addfinalizer(dispatcher.reset_eval_environment_runtime_for_testing)
    request.addfinalizer(lambda: eval_environment_registry.restore(saved_environments))
    dispatcher.reset_eval_environment_runtime_for_testing()
    eval_environment_registry.register(EvalEnvironmentContribution(name=name, environment_root=root, **options))
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("simulation-owner"), title="Simulation modes"
    )
    if mode == "legacy_default":
        # A session accepted by the previous engine must reopen without rewriting its fingerprint/state.
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.insert(EvaluationEnvironmentSession).values(
                    conversation_id=conversation.id,
                    eval_environment=name,
                    environment_fingerprint=hashlib.sha256(source).hexdigest(),
                    next_interaction=0,
                    state_updates={"tasks": {"old-task": {"name": "Retained memo", "status": "open"}}},
                )
            )

    async def call(tool_name, arguments):
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment=name, conversation_id=conversation.id, tool_name=tool_name, arguments=arguments
        )

    created = await call("create_tasks", {"tasks": [{"name": "Write the memo"}]})
    loaded = await call("get_task", {"task_uuids": ["task-1"]})
    state = await dispatcher.eval_environment_state_snapshot(name, conversation.id)
    assert judge_context(eval_environment=name)["entity_aliases"] == ({} if mode == "legacy_default" else None)
    if mode == "legacy_default":
        assert created["created"][0]["name"] == loaded["tasks"][0]["name"] == "Write the memo"
        assert created["created"][0]["assignees"][0]["user_id"] == eval_actor_subject()
        assert state["tasks"]["task-1"]["name"] == "Write the memo"
        assert (await call("get_task", {"task_uuids": ["old-task"]}))["tasks"][0]["name"] == "Retained memo"
        assert await call("get_account_information", {"account_id": "absent"}) == {
            "account": None,
            "key_contacts": [],
            "found": False,
        }
    elif mode == "generic_v1":
        assert created == {"created": [{"task_uuid": "task-1"}]}
        assert loaded == {"tasks": []} and state == {"tasks": {}}
        with pytest.raises(dispatcher.EvalEnvironmentDispatchError):
            await call("get_account_information", {"account_id": "absent"})
    else:
        assert created == {"accepted": "Write the memo"}
        assert loaded == {"custom_title": "Write the memo"} and state == {"objects": {"title": "Write the memo"}}
        bad_read = True
        with pytest.raises(EvalEnvironmentError, match="cannot write state"):
            await call("get_task", {"task_uuids": ["task-1"]})
        assert await dispatcher.eval_environment_state_snapshot(name, conversation.id) == state
    async with get_async_session() as session:
        saved = await session.scalar(
            sa.text("SELECT environment_fingerprint FROM evaluation_environment_sessions WHERE conversation_id=:id"),
            {"id": conversation.id},
        )
    expected = source if mode == "legacy_default" else b"generic_v1\0" + source
    assert saved == hashlib.sha256(expected).hexdigest()
