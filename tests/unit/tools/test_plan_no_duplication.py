"""Plan lifecycle: one artifact is created, then that same artifact is updated.

Reproduces the user-reported duplication scenario at the tool boundary: ask for
a plan (``planning``), then ask to change it (``update_plan``). The assertions
prove a single ``draft_plan`` artifact is created and the *same* artifact is
mutated in place (version bumped, step status changed) — never a second plan.
"""

from types import SimpleNamespace

import pytest

from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from config.settings import MAIN_AGENT_NAME
from framework.agents.agent import Agent
from framework.context.tool_context import set_runtime_artifact_types
from framework.models.agent_models import PlanOperation
from framework.services.artifact_service import ArtifactService
from framework.tools.catalog import PLANNING_TOOL_NAMES
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import plan_update, planning

pytestmark = [pytest.mark.unit]


def test_planning_and_update_plan_share_agent_scope():
    """The plan artifact tools belong only to MainAgent."""
    for tool_name in PLANNING_TOOL_NAMES:
        targets = {name for name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if tool_name in tools}
        assert targets == {MAIN_AGENT_NAME}, tool_name


def test_planning_is_a_normal_assignable_tool_and_reflection_is_not_catalogued():
    from framework.registry import tool_registry

    assert tool_registry.get_tool("planning") is not None
    assert tool_registry.get_tool("reflection") is None
    assert "planning" in SYSTEM_AGENT_TOOL_DEFAULTS["MainAgent"]


def test_selected_planning_tool_includes_update_plan_tool():
    """Selecting planning also exposes update_plan so the model can revise a draft."""
    agent = Agent(name="MainAgent", llm_service=None, enable_reflection=False)
    agent.register_tool(planning.planning._tool)
    agent.register_tool(plan_update.update_plan._tool)
    set_runtime_artifact_types(frozenset({"draft_plan"}))

    try:
        tool_names = {
            definition["function"]["name"] for definition in agent._resolve_selected_tool_definitions(["planning"])
        }
    finally:
        set_runtime_artifact_types(None)

    assert {"planning", "update_plan"} <= tool_names


class _FakeArtifactStore:
    """In-memory ArtifactService stand-in shared by ``planning`` + ``update_plan``."""

    def __init__(self) -> None:
        self.artifacts: dict[str, SimpleNamespace] = {}
        self.order: list[str] = []
        self.create_calls: list[dict] = []

    def _make(self, **kwargs) -> SimpleNamespace:
        artifact_id = kwargs.get("artifact_id") or f"art_{len(self.order) + 1}"
        artifact = SimpleNamespace(
            id=artifact_id,
            artifact_type=kwargs["artifact_type"],
            conversation_id=kwargs["conversation_id"],
            content=kwargs["content"],
            state=kwargs.get("state") or {},
            created_by_part_id=kwargs.get("created_by_part_id"),
            updated_by_part_id=kwargs.get("updated_by_part_id"),
            created_at=None,
            updated_at=None,
        )
        if artifact_id not in self.artifacts:
            self.order.append(artifact_id)
        self.artifacts[artifact_id] = artifact
        return artifact

    async def create_artifact(self, **kwargs):
        self.create_calls.append(kwargs)
        return self._make(**kwargs)

    async def create_artifact_with_context(self, **kwargs):
        return await self.create_artifact(**kwargs)

    async def update_artifact_content(self, **kwargs):
        artifact = self.artifacts[kwargs["artifact_id"]]
        artifact.content = kwargs["content"]
        artifact.updated_by_part_id = kwargs.get("updated_by_part_id")
        return artifact

    async def update_artifact_content_state_with_context(self, **kwargs):
        artifact = self.artifacts[kwargs["artifact_id"]]
        artifact.content = kwargs["content"]
        artifact.state = {**artifact.state, **kwargs.get("state", {})}
        artifact.updated_by_part_id = kwargs.get("updated_by_part_id")
        return artifact

    async def update_artifact_state(self, artifact_id: str, state: dict):
        artifact = self.artifacts[artifact_id]
        artifact.state = {**artifact.state, **state}
        return artifact

    async def get_artifact(self, artifact_id: str):
        return self.artifacts.get(artifact_id)

    async def get_artifacts_by_conversation(self, conversation_id: str):
        return [self.artifacts[aid] for aid in self.order if self.artifacts[aid].conversation_id == conversation_id]


def _install_store(monkeypatch: pytest.MonkeyPatch, store: _FakeArtifactStore) -> None:
    for name in (
        "create_artifact",
        "create_artifact_with_context",
        "update_artifact_content",
        "update_artifact_content_state_with_context",
        "update_artifact_state",
        "get_artifact",
        "get_artifacts_by_conversation",
    ):
        monkeypatch.setattr(ArtifactService, name, getattr(store, name))


@pytest.mark.asyncio
async def test_create_then_update_mutates_a_single_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    conversation_id = "conv-plan-dup"
    store = _FakeArtifactStore()
    _install_store(monkeypatch, store)

    # 1) Agent authors a plan -> exactly one draft_plan artifact is created, no LLM call.
    plan_results = [
        item
        async for item in planning.planning(
            title="Launch plan",
            steps=["Gather requirements", "Draft outline"],
            runtime=build_tool_runtime_context(
                call_id="call_planning",
                conversation_id=conversation_id,
                message_id="msg-1",
            ),
        )
    ]
    tool_result = plan_results[-1]
    [artifact_id] = tool_result["artifact_ids"]

    assert "artifact_id" not in tool_result, "artifact_ids is the only plan reference contract"
    assert "plan_uuid" not in tool_result, "artifact_ids is the only plan reference contract"
    assert len(store.create_calls) == 1, "asking for a plan must create exactly one artifact"
    assert len(store.artifacts) == 1
    created = store.artifacts[artifact_id]
    assert created.content["version"] == 1
    assert created.content["title"] == "Launch plan"
    assert [s["status"] for s in created.content["steps"]] == ["pending", "pending"]

    # 2) Update that plan by its artifact_id -> the SAME artifact is mutated, no new plan.
    update_results = [
        item
        async for item in plan_update.update_plan(
            artifact_id=artifact_id,
            updates=[plan_update.StepUpdate(operation=PlanOperation.COMPLETE_STEP, step_id="step_1")],
            runtime=build_tool_runtime_context(
                call_id="call_plan_update",
                conversation_id=conversation_id,
                message_id="msg-2",
            ),
        )
    ]
    updated = update_results[-1]

    assert len(store.create_calls) == 1, "updating a plan must NOT create a second artifact"
    assert len(store.artifacts) == 1, "still exactly one plan after the update"
    assert "artifact_id" not in updated, "update result carries only artifact_ids"
    assert "plan_uuid" not in updated, "update result carries no plan_uuid"
    assert updated["artifact_ids"] == [artifact_id], "update targets the same artifact id"
    assert updated["version"] == 2, "the single plan's version is bumped in place"
    step_status = {s["id"]: s["status"] for s in updated["steps"]}
    assert step_status == {"step_1": "completed", "step_2": "pending"}
