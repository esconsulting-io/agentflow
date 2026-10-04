"""An optional Literal parameter must let a strict model send null.

Strict tool calling makes the model fill every property. ``Literal[...] | None`` was exported as
``{"type": ["string", "null"], "enum": [...]}``, and since ``enum`` constrains every value, null was rejected: the model
had to invent a filter value. The exported schema of a real ``Tool`` must accept both null and the listed values, and
the tool must run with null.
"""

from __future__ import annotations

import json
from typing import Literal

import jsonschema
import pytest

from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool

pytestmark = [pytest.mark.integration]


def _mailbox_tool() -> Tool:
    async def list_mail(view: Literal["messages", "threads"], folder: Literal["inbox", "sent"] | None = None) -> dict:
        return {"view": view, "folder": folder}

    return Tool(name="list_mail_probe", description="Lists mail.", func=list_mail)


def test_optional_literal_schema_accepts_null_and_its_values() -> None:
    tool = _mailbox_tool()
    schema = tool._openai_parameters_schema

    folder = schema["properties"]["folder"]
    assert None in folder["enum"]
    jsonschema.validate({"view": "messages", "folder": None}, schema)
    jsonschema.validate({"view": "messages", "folder": "sent"}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"view": "messages", "folder": "spam"}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"view": None, "folder": None}, schema)


@pytest.mark.asyncio
async def test_tool_runs_with_the_null_a_strict_model_sends() -> None:
    tool = _mailbox_tool()
    results = [
        event.content
        async for event in tool.run(
            input=json.dumps({"view": "threads", "folder": None}),
            runtime=build_tool_runtime_context(call_id="call_nullable_enum"),
        )
        if event.type == EventType.END
    ]
    assert [result["result"] for result in results] == [{"view": "threads", "folder": None}]
