"""Plan lifecycle: one artifact is created, then that same artifact is updated.

Reproduces the user-reported duplication scenario at the tool boundary: ask for
a plan (``planning``), then ask to change it (``update_plan``). The assertions
prove a single ``draft_plan`` artifact is created and the *same* artifact is
mutated in place (version bumped, step status changed) — never a second plan.
"""

import json
from types import SimpleNamespace

import pytest

from framework.agents.agent import Agent
from framework.registry import tool_registry
from framework.services.artifact_service import ArtifactService
from tools.internal import plan_update, planning

pytestmark = [pytest.mark.unit]


def test_planning_tool_registered_on_target_agents():
    """The planning tool attaches to its decorator-targeted agents via the normal
    registration path, and is not exposed to agents that are not targeted."""
    main = Agent(name="MainAgent", llm_service=None, enable_reflection=False)
    main._ensure_initialized()
    assert "planning" in main.tool_manager.tools
    assert "update_plan" in main.tool_manager.tools

    other = Agent(name="UnrelatedAgent", llm_service=None)
    other._ensure_initialized()
    assert "planning" not in other.tool_manager.tools


def test_planning_and_update_plan_share_agent_scope():
    """`planning` and `update_plan` are a pair: an agent that can create a plan must
    also be able to advance it. Their decorator-declared agent scopes must stay
    identical so a SlackAgent-created plan can never be stillborn (statuses stuck)."""
    planning_targets = tool_registry.get_decorator_tool_target_agents("planning")
    update_plan_targets = tool_registry.get_decorator_tool_target_agents("update_plan")
    assert planning_targets == update_plan_targets
    assert "SlackAgent" in planning_targets


def test_planning_is_a_normal_tool_not_a_capability():
    """`planning` is a normal, always-available decorator-targeted tool (like
    `update_plan`), disablable via the tool catalog. `reflection` remains the only
    capability tool (it has no LLM-callable tool)."""
    assert tool_registry.is_capability_tool("planning") is False
    assert "planning" not in tool_registry.get_capability_tools()
    assert tool_registry.is_capability_tool("reflection") is True
    # Attached to the same agents like any normal tool, not gated by a flag.
    assert "MainAgent" in tool_registry._decorator_declared_targets.get("planning", set())


def test_selected_planning_tool_includes_update_plan_tool():
    """Selecting planning also exposes update_plan so the model can revise a draft."""
    agent = Agent(name="MainAgent", llm_service=None, enable_reflection=False)
    agent._ensure_initialized()

    tool_names = {
        definition["function"]["name"] for definition in agent._resolve_selected_tool_definitions(["planning"])
    }

    assert {"planning", "update_plan"} <= tool_names


def _llm_stream_chunk(content: str) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


async def _llm_stream(*pieces: str):
    for piece in pieces:
        yield _llm_stream_chunk(piece)


def _planning_response_payload(response_format: dict, steps: list[str]) -> str:
    schema = response_format["json_schema"]["schema"]
    properties = schema["properties"]
    return json.dumps(
        {
            "plan_uuid": properties["plan_uuid"]["enum"][0],
            "version": 1,
            "original_query": properties["original_query"]["enum"][0],
            "steps": [
                {"id": f"step_{i + 1}", "content": step, "status": "pending", "order": i}
                for i, step in enumerate(steps)
            ],
        }
    )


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


class _PlanningLLM:
    def __init__(self, steps: list[str]) -> None:
        self._steps = steps

    async def create_chat_completion(self, **kwargs):
        payload = _planning_response_payload(kwargs["response_format"], self._steps)
        # Split across chunks to exercise the streaming JSON assembler.
        return _llm_stream(payload[:90], payload[90:200], payload[200:])


@pytest.mark.asyncio
async def test_create_then_update_mutates_a_single_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    conversation_id = "conv-plan-dup"
    store = _FakeArtifactStore()
    _install_store(monkeypatch, store)
    monkeypatch.setattr(
        planning.ServiceRegistry,
        "get",
        lambda *_a, **_k: _PlanningLLM(["Gather requirements", "Draft outline"]),
    )

    # 1) User asks for a plan -> exactly one draft_plan artifact is created.
    plan_results = [
        item
        async for item in planning.planning(
            query="Plan a launch",
            conversation_id=conversation_id,
            message_id="msg-1",
        )
    ]
    tool_result = plan_results[-1]
    plan_uuid = tool_result["plan_uuid"]

    assert len(store.create_calls) == 1, "asking for a plan must create exactly one artifact"
    assert len(store.artifacts) == 1
    created = store.artifacts[next(iter(store.artifacts))]
    created_version = created.content["version"]
    assert created_version == 1
    assert [s["status"] for s in created.content["steps"]] == ["pending", "pending"]

    # 2) User asks to update that plan -> the SAME artifact is mutated, no new plan.
    update_results = [
        item
        async for item in plan_update.update_plan(
            plan_uuid=plan_uuid,
            updates=[{"operation": "complete_step", "step_id": "step_1"}],
            conversation_id=conversation_id,
            message_id="msg-2",
        )
    ]
    updated = update_results[-1]

    assert len(store.create_calls) == 1, "updating a plan must NOT create a second artifact"
    assert len(store.artifacts) == 1, "still exactly one plan after the update"
    assert updated["plan_uuid"] == plan_uuid, "update targets the same plan_uuid"
    assert updated["artifact_id"] == created.id, "update targets the same artifact id"
    assert updated["version"] == 2, "the single plan's version is bumped in place"
    step_status = {s["id"]: s["status"] for s in updated["steps"]}
    assert step_status == {"step_1": "completed", "step_2": "pending"}
