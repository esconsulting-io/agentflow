"""Generated drafts cross the real registration boundary before becoming reviewable."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.streaming.artifact_middleware import ArtifactMiddleware, ArtifactWriter
from agentflow_core.tools.draft import ToolDraftValidationUnavailableError
from agentflow_core.tools.sandbox.registration import resolve_sandbox_tool_registration
from agentflow_core.tools.sandbox.sugarbun_sdk import agentflow_sandbox_virtual_modules, import_sugarbun
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture
from tests.fixtures.process_settings import configure_process_settings

pytestmark = [pytest.mark.usefixtures("sugarbun_runtime")]


def _warm_worker(function_code: str):
    sugarbun = import_sugarbun()
    worker = sugarbun.Worker.spawn(memory_mb=128)
    worker.load(sugarbun.bundle_source(function_code, toolkit=True, modules=agentflow_sandbox_virtual_modules()))
    return worker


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
        "approval_required": False,
        "tags": [],
        "group": None,
    }


@pytest.fixture
def draft_artifact_storage(monkeypatch):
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
    monkeypatch.setattr(ArtifactWriter, "create_artifact_with_context", created)
    monkeypatch.setattr(ArtifactWriter, "update_artifact_content_state_with_context", updated)
    monkeypatch.setattr(ArtifactWriter, "get_artifact", AsyncMock(side_effect=rows.get))

    return rows, created, updated


async def emit(content):
    middleware = ArtifactMiddleware("conv_discount", "msg_discount", allowed_artifact_types={"draft_tool"})
    xml = f"<draft_tool>{json.dumps(content)}</draft_tool>"
    output = ""
    for start in range(0, len(xml), 37):
        output += await middleware.process_chunk(xml[start : start + 37])
    output += await middleware.flush()
    return output, middleware


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrapper", "required", "syntax", "schema", "unsafe_name", "import"])
async def test_invalid_generation_never_becomes_a_reviewable_draft(
    calculator, draft_artifact_storage, failure, monkeypatch
):
    warning = Mock()
    monkeypatch.setattr("agentflow_core.streaming.artifact_middleware.logger.warning", warning)
    rows, created, updated = draft_artifact_storage
    if failure == "wrapper":
        calculator["function_code"] = "export function calculate_discount(args) { return args; }"
    elif failure == "required":
        calculator["args_schema"]["required"] = ["price"]
    elif failure == "syntax":
        calculator["function_code"] = "export function calculate_discount(price, discount_percent) { return ( ; }"
    elif failure == "schema":
        calculator["args_schema"]["properties"]["price"]["minimum"] = "zero"
    elif failure == "import":
        calculator["function_code"] = (
            "import secret from 'https://private.example/credential-source';\n" + calculator["function_code"]
        )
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
    elif failure == "syntax":
        assert diagnostic["failure_code"] == "invalid_source"
        assert "Check syntax" in middleware.generation_feedback
    elif failure == "import":
        assert diagnostic["failure_code"] == "import_policy"
        assert "supported @agentflow/sandbox SDK" in middleware.generation_feedback
        assert "private.example" not in middleware.generation_feedback + str(diagnostic)
    else:
        assert diagnostic["failure_code"] == "invalid_schema"
    assert diagnostic["reason"] in middleware.generation_feedback
    assert "export function" not in str(diagnostic)


@pytest.mark.asyncio
async def test_generation_persists_one_draft_and_rejects_a_broken_one(calculator, draft_artifact_storage):
    rows, created, updated = draft_artifact_storage
    output, _ = await emit(calculator)
    assert 'id="art_discount"' in output
    assert 'has_renderable_payload="true"' in output
    assert rows["art_discount"].content == calculator
    assert rows["art_discount"].state == {"stream_status": "complete"}

    broken = copy.deepcopy(calculator)
    broken["function_code"] = "export function calculate_discount(args) { return args; }"
    output, middleware = await emit(broken)
    assert output == ""
    assert "Function parameters" in middleware.generation_feedback
    assert rows["art_discount"].content == calculator
    assert (created.await_count, updated.await_count) == (1, 0)


@pytest.mark.asyncio
async def test_generation_explains_unavailable_validation_without_publishing(
    calculator, draft_artifact_storage, monkeypatch
):
    configure_process_settings(monkeypatch, SUGARBUN_CLI="/missing/sugarbun")
    with pytest.raises(ToolDraftValidationUnavailableError):
        await emit(calculator)
    assert draft_artifact_storage[0] == {}


@pytest.mark.asyncio
async def test_malformed_generated_json_does_not_escape_as_raw_code(draft_artifact_storage):
    middleware = ArtifactMiddleware("conv_discount", "msg_discount", allowed_artifact_types={"draft_tool"})
    output = await middleware.process_chunk('<draft_tool>{"name": "calculate_discount", nope}</draft_tool>')
    assert output == ""
    assert "Invalid tool draft:" in middleware.generation_feedback
    assert "description: Field required" in middleware.generation_feedback
    assert "<draft_tool>" not in output
    assert draft_artifact_storage[0] == {}


@pytest.mark.asyncio
async def test_reviewed_calculator_runs_with_registration_parameter_order(calculator, draft_artifact_storage):
    await emit(calculator)
    draft = draft_artifact_storage[0]["art_discount"].content
    resolved = resolve_sandbox_tool_registration(
        name=draft["name"],
        description=draft["description"],
        function_code=draft["function_code"],
        export_name=draft["export_name"],
        args_schema=draft["args_schema"],
    )
    sugarbun = import_sugarbun()
    worker = _warm_worker(draft["function_code"])
    assert [tool["param_names"] for tool in worker.tools] == [resolved.param_names]

    def invoke(args):
        return worker.call(resolved.export_name, args, allow_net=[], timeout_s=5).value

    try:
        assert invoke({"price": 100, "discount_percent": 20}) == {"final_price": 80}
        assert invoke({"price": 19.99, "discount_percent": 15}) == {"final_price": 16.99}
        for args, message in [
            ({"discount_percent": 20}, 'needs the parameter "price"'),
            ({"price": "100", "discount_percent": 20}, "price must"),
            ({"price": -1, "discount_percent": 20}, "price must"),
            ({"price": 100}, 'needs the parameter "discount_percent"'),
            ({"price": 100, "discount_percent": "20"}, "discount_percent must"),
            ({"price": 100, "discount_percent": -1}, "discount_percent must"),
            ({"price": 100, "discount_percent": 101}, "discount_percent must"),
        ]:
            with pytest.raises(sugarbun.SugarbunError, match=message):
                invoke(args)
    finally:
        worker.close()


@pytest.mark.asyncio
async def test_defaulted_parameters_survive_draft_registration_and_invocation(calculator, draft_artifact_storage):
    calculator["function_code"] = (
        "export function calculate_discount(price, discount_percent = 20) { "
        "return {final_price: price * (1 - discount_percent / 100)}; }"
    )
    calculator["args_schema"]["required"] = ["price"]
    output, _ = await emit(calculator)
    assert 'id="art_discount"' in output
    draft = draft_artifact_storage[0]["art_discount"].content
    resolved = resolve_sandbox_tool_registration(
        name=draft["name"],
        description=draft["description"],
        function_code=draft["function_code"],
        args_schema=draft["args_schema"],
    )
    assert resolved.param_names == ["price", "discount_percent"]
    worker = _warm_worker(draft["function_code"])
    try:
        for args, expected in [
            ({"price": 100}, 80),
            ({"price": 100, "discount_percent": 0}, 100),
            ({"price": 100, "discount_percent": 50}, 50),
        ]:
            assert worker.call(resolved.export_name, args, allow_net=[], timeout_s=5).value == {"final_price": expected}
    finally:
        worker.close()

    invalid = copy.deepcopy(calculator)
    invalid["args_schema"]["required"] = ["price", "discount_percent"]
    output, middleware = await emit(invalid)
    assert 'Input rules require: ["discount_percent", "price"]' in middleware.generation_feedback
    assert 'Function requires: ["price"]' in middleware.generation_feedback
    assert draft_artifact_storage[0]["art_discount"].content == calculator
