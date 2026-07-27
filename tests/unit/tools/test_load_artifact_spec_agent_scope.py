"""Production-regression coverage for ``load_artifact_spec``.

Named after failure modes observed in LLM Obs. A reintroduced production bug
must fail at least one assertion here.

Forbidden in this file (and for tool reliability generally):
- Prompt/description substring asserts
- Schema inventory / frozenset parametrization theater
- Mock-kwargs choreography (``assert scope == []``, call-count bookkeeping)
- Soft-repair guards phrased as message cosmetics

Required shape: arrange the production preconditions, exercise the real
``Tool.run`` or tool body path, assert an observable outcome that would be
wrong if the bug returned.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.artifacts import Artifact
from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal import load_artifact_spec as load_artifact_spec_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _bind_agent_context():
    set_full_context_fixture(
        bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"), agent_id="agent-main"
    )
    yield
    clear_context()


def _artifact(*, name: str, body: str) -> Artifact:
    return Artifact(
        id=f"id-{name}",
        name=name,
        description=f"{name} summary",
        label=name,
        icon="sparkles",
        body=body,
        default_status="Draft",
        in_progress_status="",
    )


def _patch_catalog(monkeypatch: pytest.MonkeyPatch, artifacts: list[Artifact]) -> None:
    async def _list_artifacts(*, db, agent_id, scope=None):
        return list(artifacts)

    monkeypatch.setattr(load_artifact_spec_module, "list_artifacts", _list_artifacts)
    monkeypatch.setattr(load_artifact_spec_module, "get_database", AsyncMock(return_value=object()))


async def test_workflow_simulation_must_not_block_spec_load(monkeypatch: pytest.MonkeyPatch):
    """Prod (LLM Obs): simulation rejected load_artifact_spec as an external mutator.

    Reintroducing that block leaves workflow-sim agents unable to load tag
    contracts before emitting artifacts.
    """
    _patch_catalog(monkeypatch, [_artifact(name="report", body="REPORT_SPEC_BODY")])

    try:
        events = [
            event
            async for event in load_artifact_spec_module.load_artifact_spec.get().run(
                input='{"artifact_type": "report"}',
                runtime=build_tool_runtime_context(
                    call_id="sim_load_artifact_spec",
                    request_context=RuntimeContext(
                        automated=True,
                        simulate=True,
                        origin_type="workflow_chat",
                    ),
                ),
                stream=True,
                verbose=False,
            )
        ]
    except Exception as exc:
        raise AssertionError(f"workflow simulation must allow load_artifact_spec; blocked with {exc!r}") from exc

    errors = [event for event in events if event.type == EventType.ERROR]
    assert not errors, f"simulation blocked load_artifact_spec: {[e.content for e in errors]}"
    assert any(event.type == EventType.DELTA and event.content == "REPORT_SPEC_BODY" for event in events)
    end = next(event for event in events if event.type == EventType.END)
    assert end.content["success"] is True
    assert end.content["result"] == "REPORT_SPEC_BODY"


async def test_unbound_type_does_not_return_another_bound_spec(monkeypatch: pytest.MonkeyPatch):
    """Prod (LLM Obs): draft_email miss when only other types are bound.

    If agent scoping breaks and the tool returns the first/only catalog body,
    this fails. Bare not-found is correct — do not soft-repair with a catalog list.
    """
    _patch_catalog(monkeypatch, [_artifact(name="report", body="SHOULD_NOT_LEAK")])

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("draft_email")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "SHOULD_NOT_LEAK" not in str(exc_info.value)


async def test_non_llm_authored_type_does_not_return_decoy_body(monkeypatch: pytest.MonkeyPatch):
    """Non-authored types (e.g. python_execution_result) must not be loadable as specs.

    One representative type — not a frozenset inventory sweep.
    """
    decoy = _artifact(name="python_execution_result", body="DECOY_BODY")
    _patch_catalog(monkeypatch, [decoy])

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("python_execution_result")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "DECOY_BODY" not in str(exc_info.value)


async def test_empty_teaching_body_does_not_soft_succeed(monkeypatch: pytest.MonkeyPatch):
    """Empty catalog body must fail loudly — not return coaching prose as success."""
    _patch_catalog(monkeypatch, [_artifact(name="custom_blank", body="")])

    with pytest.raises(ToolError) as exc_info:
        result = await load_artifact_spec_module.load_artifact_spec("custom_blank")
        raise AssertionError(f"empty body soft-succeeded with {result!r}")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
