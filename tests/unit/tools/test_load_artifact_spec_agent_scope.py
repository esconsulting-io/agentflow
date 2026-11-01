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
from framework.context.tool_context import clear_context, set_artifacts
from framework.exceptions import ToolError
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
    monkeypatch.setattr(load_artifact_spec_module, "get_artifact_brand_guidance", AsyncMock(return_value=""))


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


@pytest.mark.parametrize("name", ["draft_skill", "draft_tool", "draft_artifact_renderer"])
async def test_main_agent_can_load_assigned_authoring_spec(monkeypatch: pytest.MonkeyPatch, name: str):
    _patch_catalog(monkeypatch, [_artifact(name=name, body="Complete authoring specification")])

    result = await load_artifact_spec_module.load_artifact_spec(name)

    assert "Complete authoring specification" in result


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


async def test_empty_runtime_scope_denies_direct_artifact_spec_lookup(monkeypatch: pytest.MonkeyPatch):
    async def _list_artifacts(*, db, agent_id, scope=None):
        assert agent_id == "agent-main"
        assert scope == []
        return []

    set_artifacts([])
    monkeypatch.setattr(load_artifact_spec_module, "list_artifacts", _list_artifacts)
    monkeypatch.setattr(load_artifact_spec_module, "get_database", AsyncMock(return_value=object()))

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("draft_email")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"


async def test_omitted_runtime_scope_filters_denied_bound_artifact(monkeypatch: pytest.MonkeyPatch):
    _patch_catalog(monkeypatch, [_artifact(name="report", body="SECRET_SPEC")])
    monkeypatch.setattr(
        load_artifact_spec_module,
        "runtime_resource_is_enabled",
        lambda *_args, **_kwargs: False,
    )

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("report")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "SECRET_SPEC" not in str(exc_info.value)
