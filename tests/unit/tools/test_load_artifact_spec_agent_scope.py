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


async def test_omitted_runtime_scope_filters_denied_bound_artifact(monkeypatch: pytest.MonkeyPatch):
    _patch_catalog(monkeypatch, [_artifact(name="report", body="SECRET_SPEC")])
    monkeypatch.setattr(
        load_artifact_spec_module,
        "runtime_resource_is_enabled",
        lambda *_args, **_kwargs: False,
    )

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("report")

    assert exc_info.value.error_type == "ARTIFACT_TYPE_NOT_FOUND"
    assert "SECRET_SPEC" not in str(exc_info.value)
