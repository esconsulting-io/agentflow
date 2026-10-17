"""Generated drafts cross the real registration boundary before becoming reviewable."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.streaming.artifact_middleware import ArtifactMiddleware, ArtifactService
from framework.tools.draft import ToolDraftValidationUnavailableError
from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.deno_argv import deno_executable_ready
from framework.tools.sandbox.registration import resolve_deno_tool_registration
from framework.tools.sandbox.worker_pool import SandboxWorker

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not deno_executable_ready(), reason="Requires the CI-provisioned Deno binary"),
]


@pytest.fixture
def calculator():
    return {
        "name": "calculate_discount",
        "description": "Calculate a discounted price.",
        "function_code": """export function calculate_discount(price, discount_percent) {
  if (typeof price !== 'number' || !Number.isFinite(price) || price < 0)
    throw new Error('price must be a non-negative number');
  if (typeof discount_percent !== 'number' || !Number.isFinite(discount_percent)
      || discount_percent < 0 || discount_percent > 100)
    throw new Error('discount_percent must be between 0 and 100');
  return {final_price: Math.round(price * (1 - discount_percent / 100) * 100) / 100};
}""",
        "args_schema": {
            "type": "object",
            "properties": {
                "discount_percent": {"type": "number", "minimum": 0, "maximum": 100},
                "price": {"type": "number", "minimum": 0},
            },
            "required": ["price", "discount_percent"],
            "additionalProperties": False,
        },
        "export_name": "calculate_discount",
        "sandbox_mode": "deno",
        "require_approval": False,
        "tags": [],
        "group": None,
    }


@pytest.fixture
def storage(monkeypatch):
    rows = {}

    async def create(**kwargs):
        row = SimpleNamespace(id="art_discount", **kwargs)
        rows[row.id] = row
        return row

    async def update(*, artifact_id, content, state, **kwargs):
        row = rows[artifact_id]
        row.content = content
        row.state.update(state)
        return row

    created = AsyncMock(side_effect=create)
    updated = AsyncMock(side_effect=update)
    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", created)
    monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", updated)
    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(side_effect=rows.get))
    return rows, created, updated


async def emit(content, *, artifact_id=None):
    middleware = ArtifactMiddleware("conv_discount", "msg_discount", allowed_artifact_types={"draft_tool"})
    attr = f' id="{artifact_id}"' if artifact_id else ""
    xml = f"<draft_tool{attr}>{json.dumps(content)}</draft_tool>"
    output = ""
    for start in range(0, len(xml), 37):
        output += await middleware.process_chunk(xml[start : start + 37])
    output += await middleware.flush()
    return output, middleware


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrapper", "required", "syntax", "schema", "unsafe_name"])
async def test_invalid_generation_never_becomes_a_reviewable_draft(calculator, storage, failure, monkeypatch):
    warning = Mock()
    monkeypatch.setattr("framework.streaming.artifact_middleware.logger.warning", warning)
    rows, created, updated = storage
    if failure == "wrapper":
        calculator["function_code"] = "export function calculate_discount(args) { return args; }"
    elif failure == "required":
        calculator["args_schema"]["required"] = ["price"]
    elif failure == "syntax":
        calculator["function_code"] = "export function calculate_discount(price, discount_percent) { return ( ; }"
    elif failure == "schema":
        calculator["args_schema"]["properties"]["price"]["minimum"] = "zero"
    else:
        calculator["args_schema"]["properties"]["/private/token=do-not-expose"] = {"type": "string"}
        calculator["args_schema"]["properties"]["ghp_" + "x" * 30] = {"type": "string"}

    output, middleware = await emit(calculator)

    assert output == ""
    assert middleware.generation_feedback is not None
    assert "artifact-marker" not in output
    assert "export function" not in output
    assert await middleware.process_chunk("Ready to save!") == ""
    assert rows == {}
    created.assert_not_awaited()
    updated.assert_not_awaited()
    diagnostic = warning.call_args.kwargs["data"]
    assert diagnostic["conversation_id"] == "conv_discount"
    assert diagnostic["message_id"] == "msg_discount"
    if failure == "wrapper":
        assert 'Declared inputs: ["discount_percent", "price"]' in middleware.generation_feedback
        assert 'Function parameters: ["args"]' in middleware.generation_feedback
        assert diagnostic["failure_code"] == "parameter_names_mismatch"
    elif failure == "required":
        assert 'Input rules require: ["price"]' in middleware.generation_feedback
        assert 'Function requires: ["discount_percent", "price"]' in middleware.generation_feedback
        assert diagnostic["failure_code"] == "required_inputs_mismatch"
    elif failure == "unsafe_name":
        assert "non-identifier" in middleware.generation_feedback
        assert "/private/" not in output + str(diagnostic)
        assert "do-not-expose" not in output + str(diagnostic)
        assert "ghp_" not in output + str(diagnostic)
        assert "[REDACTED]" in middleware.generation_feedback
    else:
        assert diagnostic["failure_code"] in {"invalid_schema", "registration_failed"}
    assert diagnostic["reason"] in middleware.generation_feedback
    assert "export function" not in str(diagnostic)


@pytest.mark.asyncio
async def test_generation_and_revision_preserve_one_draft_and_reject_a_broken_revision(calculator, storage):
    rows, created, updated = storage
    output, _ = await emit(calculator)
    assert 'id="art_discount"' in output
    assert 'has_renderable_payload="true"' in output
    assert rows["art_discount"].content == calculator
    assert rows["art_discount"].state == {"stream_status": "complete"}

    revised = copy.deepcopy(calculator)
    revised["description"] = "Calculate a discounted price, rounded to cents."
    output, _ = await emit(revised, artifact_id="art_discount")
    assert 'id="art_discount"' in output
    assert rows["art_discount"].content == revised
    assert created.await_count == 1
    assert updated.await_count == 1

    broken = copy.deepcopy(revised)
    broken["function_code"] = "export function calculate_discount(args) { return args; }"
    output, middleware = await emit(broken, artifact_id="art_discount")
    assert output == ""
    assert "Function parameters" in middleware.generation_feedback
    assert rows["art_discount"].content == revised
    assert updated.await_count == 1


@pytest.mark.asyncio
async def test_generation_explains_unavailable_validation_without_publishing(calculator, storage, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_DENO_PATH", "/missing/deno")
    with pytest.raises(ToolDraftValidationUnavailableError):
        await emit(calculator)
    assert storage[0] == {}


@pytest.mark.asyncio
async def test_malformed_generated_json_does_not_escape_as_raw_code(storage):
    middleware = ArtifactMiddleware("conv_discount", "msg_discount", allowed_artifact_types={"draft_tool"})
    output = await middleware.process_chunk('<draft_tool>{"name": "calculate_discount", nope}</draft_tool>')
    assert output == ""
    assert "incomplete or invalid" in middleware.generation_feedback
    assert "<draft_tool>" not in output
    assert storage[0] == {}


@pytest.mark.asyncio
async def test_reviewed_calculator_runs_with_registration_parameter_order(calculator, storage, tmp_path):
    await emit(calculator)
    draft = storage[0]["art_discount"].content
    resolved = resolve_deno_tool_registration(
        name=draft["name"],
        description=draft["description"],
        function_code=draft["function_code"],
        export_name=draft["export_name"],
        args_schema=draft["args_schema"],
    )
    materialize_sandbox_bundle(bundle_dir=str(tmp_path), source=draft["function_code"])
    worker = SandboxWorker(bundle_dir=str(tmp_path), network_allowlist=())

    def invoke(args):
        return worker.invoke(
            export_name=resolved.export_name,
            args=args,
            param_names=resolved.param_names,
            network_allowlist=(),
            timeout=5,
        )

    try:
        assert invoke({"price": 100, "discount_percent": 20}) == {"final_price": 80}
        assert invoke({"price": 19.99, "discount_percent": 15}) == {"final_price": 16.99}
        for args, message in [
            ({"discount_percent": 20}, "price must"),
            ({"price": "100", "discount_percent": 20}, "price must"),
            ({"price": -1, "discount_percent": 20}, "price must"),
            ({"price": 100}, "discount_percent must"),
            ({"price": 100, "discount_percent": "20"}, "discount_percent must"),
            ({"price": 100, "discount_percent": -1}, "discount_percent must"),
            ({"price": 100, "discount_percent": 101}, "discount_percent must"),
        ]:
            with pytest.raises(RuntimeError, match=message):
                invoke(args)
    finally:
        worker.close()


@pytest.mark.asyncio
async def test_defaulted_parameters_survive_draft_registration_and_invocation(calculator, storage, tmp_path):
    calculator["function_code"] = (
        "export function calculate_discount(price, discount_percent = 20) { "
        "return {final_price: price * (1 - discount_percent / 100)}; }"
    )
    calculator["args_schema"]["required"] = ["price"]
    output, _ = await emit(calculator)
    assert 'id="art_discount"' in output
    draft = storage[0]["art_discount"].content
    resolved = resolve_deno_tool_registration(
        name=draft["name"],
        description=draft["description"],
        function_code=draft["function_code"],
        args_schema=draft["args_schema"],
    )
    assert resolved.param_names == ["price", "discount_percent"]
    materialize_sandbox_bundle(bundle_dir=str(tmp_path), source=draft["function_code"])
    worker = SandboxWorker(bundle_dir=str(tmp_path), network_allowlist=())
    try:
        for args, expected in [
            ({"price": 100}, 80),
            ({"price": 100, "discount_percent": 0}, 100),
            ({"price": 100, "discount_percent": 50}, 50),
        ]:
            assert worker.invoke(
                export_name=resolved.export_name,
                args=args,
                param_names=resolved.param_names,
                network_allowlist=(),
                timeout=5,
            ) == {"final_price": expected}
    finally:
        worker.close()

    invalid = copy.deepcopy(calculator)
    invalid["args_schema"]["required"] = ["price", "discount_percent"]
    output, middleware = await emit(invalid, artifact_id="art_discount")
    assert 'Input rules require: ["discount_percent", "price"]' in middleware.generation_feedback
    assert 'Function requires: ["price"]' in middleware.generation_feedback
    assert storage[0]["art_discount"].content == calculator


@pytest.mark.asyncio
async def test_nonstreaming_persistence_value_error_is_not_model_repair_feedback(monkeypatch):
    failure = ValueError("private storage policy failure")
    save = AsyncMock(side_effect=failure)
    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", save)
    middleware = ArtifactMiddleware("conv_failure", "msg_failure", allowed_artifact_types={"draft_artifact_renderer"})
    source = '@surface draft catalog=basic\n@root\n<Text id="title">Example</Text>'
    content = {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {}}

    with pytest.raises(ValueError) as caught:
        await middleware.process_chunk(f"<draft_artifact_renderer>{json.dumps(content)}</draft_artifact_renderer>")

    assert caught.value is failure
    assert middleware.generation_feedback is None
    save.assert_awaited_once()
