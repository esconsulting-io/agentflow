from __future__ import annotations

import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

from app.endpoints import internal_evals
from app.endpoints.internal_evals import _validate_fixture_set_header
from app.endpoints.shared import BaseAgentRequest
from framework.evals import dispatcher
from framework.extensions import (
    AgentFlowExtension,
    EvalFixtureArgumentPhase,
    EvalFixtureArgumentRequest,
    EvalFixtureDataset,
    EvalFixtureReferenceGuidance,
    EvalFixtureSetContribution,
    EvalFixtureSetError,
    EvalFixtureSetRegistry,
    ExtensionRegistry,
    discover_extensions,
    load_extensions,
    register_eval_fixture_set,
)
from framework.extensions.eval_fixture_sets import eval_fixture_set_registry
from framework.extensions.migrations import build_migration_plan
from scripts.eval import local_runner

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _packaged_fixture_set(tmp_path: Path, name: str = "customer") -> EvalFixtureSetContribution:
    fixture_root = tmp_path / name
    fixture_root.mkdir()
    (fixture_root / "world.v1.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "fixture_set": name,
                "initial_state": {},
                "interactions": [
                    {
                        "tool": "customer_lookup",
                        "arguments": {"_default": True},
                        "result": {"owner": name},
                        "access": "read",
                        "is_default": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    scenario_file = tmp_path / f"{name}.json"
    scenario_file.write_text("[]", encoding="utf-8")
    return EvalFixtureSetContribution(
        name=name,
        fixture_root=fixture_root.resolve(),
        datasets=(EvalFixtureDataset(id=f"{name}_smoke", scenario_file=scenario_file.resolve()),),
    )


@pytest.fixture(autouse=True)
def _restore_fixture_registry():
    snapshot = eval_fixture_set_registry.snapshot()
    dispatcher.reset_fixture_runtime_for_testing()
    local_runner._load_registered_eval_fixture_sets.cache_clear()
    try:
        yield
    finally:
        eval_fixture_set_registry.restore(snapshot)
        dispatcher.reset_fixture_runtime_for_testing()
        local_runner._load_registered_eval_fixture_sets.cache_clear()


def test_fixture_registry_rejects_duplicate_names_and_dataset_ids(tmp_path: Path) -> None:
    registry = EvalFixtureSetRegistry()
    first = _packaged_fixture_set(tmp_path, "customer")
    registry.register(first)
    registry.register(first)

    second = _packaged_fixture_set(tmp_path, "replacement")
    with pytest.raises(EvalFixtureSetError, match="already registered"):
        registry.register(
            EvalFixtureSetContribution(
                name="customer",
                fixture_root=second.fixture_root,
            )
        )
    with pytest.raises(EvalFixtureSetError, match="dataset ids are already registered"):
        registry.register(
            EvalFixtureSetContribution(
                name="other",
                fixture_root=second.fixture_root,
                datasets=first.datasets,
            )
        )


def test_fixture_registry_rejects_missing_packaged_world(tmp_path: Path) -> None:
    fixture_root = tmp_path / "empty"
    fixture_root.mkdir()
    with pytest.raises(EvalFixtureSetError, match="no world.v1.json"):
        EvalFixtureSetRegistry().register(EvalFixtureSetContribution(name="empty", fixture_root=fixture_root.resolve()))


@pytest.mark.asyncio
async def test_registered_fixture_set_drives_endpoint_runner_and_dispatch(tmp_path: Path) -> None:
    contribution = _packaged_fixture_set(tmp_path)
    register_eval_fixture_set(contribution)

    assert _validate_fixture_set_header("customer") == "customer"
    job = local_runner.EvalJob(
        id="job",
        batch_id="batch",
        dataset_id="customer_smoke",
        model="",
        tag="customer",
        config={},
    )
    assert local_runner._resolve_fixture_set(job, {}) == "customer"
    assert local_runner._resolve_dataset_file(job, {}) == str(contribution.datasets[0].scenario_file)
    assert await dispatcher.dispatch_fixture_tool(
        fixture_set="customer",
        conversation_id="conversation",
        tool_name="customer_lookup",
        arguments={"query": "account"},
    ) == {"owner": "customer"}


@pytest.mark.asyncio
async def test_internal_chat_endpoint_forwards_registered_extension_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_eval_fixture_set(_packaged_fixture_set(tmp_path))
    forwarded: dict[str, object] = {}

    async def fake_chat(**kwargs):
        forwarded.update(kwargs)
        return {"accepted": True}

    monkeypatch.setattr(internal_evals, "require_scoped_machine_principal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", fake_chat)

    response = await internal_evals.chat_with_agent_internal(
        request=BaseAgentRequest(message="Run customer eval", message_id="message-1"),
        id="agent-1",
        current_principal=object(),  # type: ignore[arg-type]
        credentials=None,
        fixture_set="customer",
    )

    assert response == {"accepted": True}
    assert forwarded["eval_fixture_set"] == "customer"


def test_unknown_fixture_set_is_rejected_at_endpoint_boundary() -> None:
    with pytest.raises(Exception) as exc_info:
        _validate_fixture_set_header("missing")
    assert getattr(exc_info.value, "status_code", None) == 422


def test_fixture_hooks_are_typed_and_optional(tmp_path: Path) -> None:
    phases: list[EvalFixtureArgumentPhase] = []

    def resolve_keys(request: EvalFixtureArgumentRequest):
        phases.append(request.phase)
        return {**request.arguments, "resolved": True}

    contribution = _packaged_fixture_set(tmp_path)
    contribution = EvalFixtureSetContribution(
        name=contribution.name,
        fixture_root=contribution.fixture_root,
        datasets=contribution.datasets,
        key_resolver=resolve_keys,
        reference_guidance=lambda: EvalFixtureReferenceGuidance(operation_reminder="Use customer fixtures."),
    )
    register_eval_fixture_set(contribution)

    assert (
        dispatcher.resolve_fixture_tool_arguments(
            fixture_set="customer",
            tool_name="customer_lookup",
            arguments={"query": "account"},
        )["resolved"]
        is True
    )
    assert phases == [EvalFixtureArgumentPhase.PRE_VALIDATION]


def test_migration_descriptor_discovery_does_not_register_fixture_sets(tmp_path: Path) -> None:
    contribution = _packaged_fixture_set(tmp_path)
    module_name = "customer_eval_fixture_extension"
    module = ModuleType(module_name)
    callback_calls = 0

    def register() -> None:
        nonlocal callback_calls
        callback_calls += 1
        register_eval_fixture_set(contribution)

    module.extension = AgentFlowExtension(id="customer-evals", version="1.0.0", register=register)
    sys.modules[module_name] = module
    try:
        result = discover_extensions([module_name])
        assert result.loaded_count == 1
        assert callback_calls == 0
        assert eval_fixture_set_registry.get("customer") is None

        build_migration_plan([module_name])
        assert callback_calls == 0
        assert eval_fixture_set_registry.get("customer") is None

        load_extensions([module_name], registry=ExtensionRegistry())
        assert callback_calls == 1
        assert eval_fixture_set_registry.get("customer") == contribution
    finally:
        sys.modules.pop(module_name, None)
