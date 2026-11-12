from __future__ import annotations

import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

from app.endpoints import internal_evals
from app.endpoints.internal_evals import _validate_eval_environment_header
from app.endpoints.shared import BaseAgentRequest
from framework.evals import dispatcher
from framework.extensions import (
    AgentFlowExtension,
    EvalEnvironmentArgumentPhase,
    EvalEnvironmentArgumentRequest,
    EvalEnvironmentContribution,
    EvalEnvironmentDataset,
    EvalEnvironmentError,
    EvalEnvironmentReferenceGuidance,
    EvalEnvironmentRegistry,
    ExtensionLoadError,
    ExtensionRegistry,
    discover_extensions,
    load_extensions,
    register_eval_environment,
)
from framework.extensions.eval_environments import eval_environment_registry
from framework.extensions.migrations import build_migration_plan
from scripts.eval import local_runner
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher


@pytest.mark.parametrize("timezone", ["", " America/New_York", "Not/AZone", "../America/New_York", False])
def test_reference_guidance_rejects_invalid_business_timezones(timezone):
    with pytest.raises(EvalEnvironmentError, match="exact IANA timezone"):
        EvalEnvironmentReferenceGuidance(timezone=timezone)


pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _packaged_eval_environment(tmp_path: Path, name: str = "customer") -> EvalEnvironmentContribution:
    environment_root = tmp_path / name
    environment_root.mkdir()
    (environment_root / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "eval_environment": name,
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
    return EvalEnvironmentContribution(
        name=name,
        environment_root=environment_root.resolve(),
        datasets=(EvalEnvironmentDataset(id=f"{name}_smoke", scenario_file=scenario_file.resolve()),),
    )


@pytest.fixture(autouse=True)
def _restore_environment_registry(monkeypatch: pytest.MonkeyPatch):
    snapshot = eval_environment_registry.snapshot()
    dispatcher.reset_eval_environment_runtime_for_testing()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    local_runner._load_registered_eval_environments.cache_clear()
    try:
        yield
    finally:
        eval_environment_registry.restore(snapshot)
        dispatcher.reset_eval_environment_runtime_for_testing()
        local_runner._load_registered_eval_environments.cache_clear()


def test_environment_registry_rejects_duplicate_names_and_dataset_ids(tmp_path: Path) -> None:
    registry = EvalEnvironmentRegistry()
    first = _packaged_eval_environment(tmp_path, "customer")
    registry.register(first)
    registry.register(first)

    second = _packaged_eval_environment(tmp_path, "replacement")
    with pytest.raises(EvalEnvironmentError, match="already registered"):
        registry.register(
            EvalEnvironmentContribution(
                name="customer",
                environment_root=second.environment_root,
            )
        )
    with pytest.raises(EvalEnvironmentError, match="dataset ids are already registered"):
        registry.register(
            EvalEnvironmentContribution(
                name="other",
                environment_root=second.environment_root,
                datasets=first.datasets,
            )
        )


def test_environment_registry_rejects_missing_environment_file(tmp_path: Path) -> None:
    environment_root = tmp_path / "empty"
    environment_root.mkdir()
    with pytest.raises(EvalEnvironmentError, match="no ENVIRONMENT.json"):
        EvalEnvironmentRegistry().register(
            EvalEnvironmentContribution(name="empty", environment_root=environment_root.resolve())
        )


@pytest.mark.asyncio
async def test_registered_eval_environment_drives_endpoint_runner_and_dispatch(tmp_path: Path) -> None:
    contribution = _packaged_eval_environment(tmp_path)
    register_eval_environment(contribution)

    assert _validate_eval_environment_header("customer") == "customer"
    job = local_runner.EvalJob(
        id="job",
        batch_id="batch",
        dataset_id="customer_smoke",
        model="",
        tag="customer",
        config={},
    )
    assert local_runner._resolve_eval_environment(job, {}) == "customer"
    assert local_runner._resolve_dataset_file(job, {}) == str(contribution.datasets[0].scenario_file)
    assert await dispatcher.dispatch_eval_environment_tool(
        eval_environment="customer",
        conversation_id="conversation",
        tool_name="customer_lookup",
        arguments={"query": "account"},
    ) == {"owner": "customer"}


@pytest.mark.asyncio
async def test_internal_chat_endpoint_forwards_registered_extension_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_eval_environment(_packaged_eval_environment(tmp_path))
    forwarded: dict[str, object] = {}

    async def fake_chat(**kwargs):
        forwarded.update(kwargs)
        return {"accepted": True}

    monkeypatch.setattr(internal_evals, "require_scoped_machine_principal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", fake_chat)

    response = await internal_evals.chat_with_agent_internal(
        request=BaseAgentRequest(message="Run customer eval", message_id="message-1"),
        agent_id="agent-1",
        current_principal=object(),  # type: ignore[arg-type]
        credentials=None,
        eval_environment="customer",
    )

    assert response == {"accepted": True}
    assert forwarded["eval_environment"] == "customer"


def test_unknown_eval_environment_is_rejected_at_endpoint_boundary() -> None:
    with pytest.raises(Exception) as exc_info:
        _validate_eval_environment_header("missing")
    assert getattr(exc_info.value, "status_code", None) == 422


def test_environment_hooks_are_typed_and_optional(tmp_path: Path) -> None:
    phases: list[EvalEnvironmentArgumentPhase] = []

    def resolve_keys(request: EvalEnvironmentArgumentRequest):
        phases.append(request.phase)
        return {**request.arguments, "resolved": True}

    contribution = _packaged_eval_environment(tmp_path)
    contribution = EvalEnvironmentContribution(
        name=contribution.name,
        environment_root=contribution.environment_root,
        datasets=contribution.datasets,
        key_resolver=resolve_keys,
        reference_guidance=lambda: EvalEnvironmentReferenceGuidance(prompt_guidance="Use customer environment data."),
    )
    register_eval_environment(contribution)

    assert (
        dispatcher._resolve_environment_lookup_arguments(
            dispatcher._load_environment("customer"),
            {"query": "account"},
            tool_name="customer_lookup",
        )["resolved"]
        is True
    )
    assert phases == [EvalEnvironmentArgumentPhase.LOOKUP]


def test_migration_descriptor_discovery_does_not_register_eval_environments(tmp_path: Path) -> None:
    contribution = _packaged_eval_environment(tmp_path)
    module_name = "customer_eval_environment_extension"
    module = ModuleType(module_name)
    callback_calls = 0

    def register() -> None:
        nonlocal callback_calls
        callback_calls += 1
        register_eval_environment(contribution)

    module.extension = AgentFlowExtension(id="customer-evals", version="1.0.0", register=register)
    sys.modules[module_name] = module
    try:
        result = discover_extensions([module_name])
        assert result.loaded_count == 1
        assert callback_calls == 0
        assert eval_environment_registry.get("customer") is None

        build_migration_plan([module_name])
        assert callback_calls == 0
        assert eval_environment_registry.get("customer") is None

        load_extensions([module_name], registry=ExtensionRegistry())
        assert callback_calls == 1
        assert eval_environment_registry.get("customer") == contribution
    finally:
        sys.modules.pop(module_name, None)


def test_failed_extension_registration_rolls_back_eval_environment(tmp_path: Path) -> None:
    contribution = _packaged_eval_environment(tmp_path)
    module_name = "failed_customer_eval_environment_extension"
    module = ModuleType(module_name)

    def register() -> None:
        register_eval_environment(contribution)
        raise RuntimeError("registration failed")

    module.extension = AgentFlowExtension(id="failed-customer-evals", version="1.0.0", register=register)
    sys.modules[module_name] = module
    try:
        with pytest.raises(ExtensionLoadError, match="registration failed"):
            load_extensions([module_name], registry=ExtensionRegistry())
        assert eval_environment_registry.get("customer") is None
    finally:
        sys.modules.pop(module_name, None)
