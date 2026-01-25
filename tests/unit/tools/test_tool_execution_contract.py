import asyncio
import json
import uuid

import pytest

from framework.exceptions import ToolValidationError
from framework.models.executable import EventType
from framework.tools.tool import Tool
from framework.tools.clean_validation import parse_tool_input_to_args


@pytest.mark.asyncio
async def test_openai_schema_dict_is_converted_and_validated():
    schema = {
        "type": "object",
        "properties": {
            "x": {"type": "integer", "description": "first"},
            "y": {"type": "string", "description": "second"},
        },
        "required": ["x"],
    }

    def echo_x(x: int, y: str | None = None) -> dict:
        return {"x": x, "y": y}

    tool = Tool(
        name=f"echo_x_{uuid.uuid4().hex}",
        description="echo x",
        func=echo_x,
        args_schema=schema,
    )

    events = []
    async for event in tool.run(input=json.dumps({"y": "hi"}), stream=False, verbose=False):
        events.append(event)

    # Should error on missing required 'x'
    assert any(e.type == EventType.ERROR for e in events)
    err = next(e for e in events if e.type == EventType.ERROR)
    assert isinstance(err.content, dict)
    assert err.content.get("error_type") == "ToolValidationError"
    assert isinstance(err.content.get("error_info"), dict)


def test_parse_tool_input_invalid_json_raises_tool_validation_error():
    with pytest.raises(ToolValidationError):
        parse_tool_input_to_args(tool_name="t", raw_input="{not-json", args_model=None)


@pytest.mark.asyncio
async def test_cancelled_error_propagates_out_of_run():
    def cancel_now() -> None:
        raise asyncio.CancelledError()

    tool = Tool(
        name=f"cancel_{uuid.uuid4().hex}",
        description="cancel",
        func=cancel_now,
    )

    async def consume():
        async for _ in tool.run(input=json.dumps({}), stream=False, verbose=False):
            pass

    with pytest.raises(asyncio.CancelledError):
        await consume()


