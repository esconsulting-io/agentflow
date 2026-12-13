"""Saved question tool responses. These never change a tool's availability or assignment."""

from __future__ import annotations

import copy
from hashlib import sha256
import json
from typing import Any, Literal, get_type_hints

from jsonschema.validators import validator_for
from mcp_types import CallToolResult
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.errors import PydanticInvalidForJsonSchema, PydanticSchemaGenerationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from framework.exceptions import ToolError
from framework.utils.validation import is_unpadded_str


class EvaluationToolMock(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    tool_id: StrictStr = Field(min_length=1, max_length=255)
    tool_name: StrictStr = Field(min_length=1, max_length=255)
    contract_hash: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    response: JsonValue

    @field_validator("tool_id", "tool_name")
    @classmethod
    def exact_identity(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("tool identities cannot include surrounding whitespace")
        return value


RECORDED_TOOL_CALLS_MAX_BYTES = 1024 * 1024


class RecordedToolCall(BaseModel):
    """One tool call of an observed turn: its exact model-sent arguments and the result the tool returned."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    tool_name: StrictStr = Field(min_length=1, max_length=255)
    arguments: dict[str, JsonValue]
    status: Literal["completed", "failed"]
    output: JsonValue = None
    error: StrictStr | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def outcome_matches_status(self) -> RecordedToolCall:
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("A recorded tool call has an error exactly when it failed")
        if self.status == "failed" and self.output is not None:
            raise ValueError("A failed recorded tool call has no output")
        return self

    @property
    def key(self) -> str:
        return recorded_call_key(self.tool_name, self.arguments)

    def replay(self, tool_name: str) -> JsonValue:
        """Return the recorded output again, or raise the recorded failure again."""
        if self.error is not None:
            raise ToolError(self.error, tool_name=tool_name, is_retryable=False, error_type="TOOL_RECORDED_ERROR")
        return copy.deepcopy(self.output)


def recorded_call_key(tool_name: str, arguments: dict[str, Any]) -> str:
    """Identify a call by its tool name and exact arguments, independent of key order."""
    return json.dumps([tool_name, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ToolBehavior(BaseModel):
    """Accepted Lab execution policy; mocks never expand assignments or grant tool authority.

    ``recorded`` replays an observed turn: each tool call must match an unconsumed recorded call with the same tool
    name and exact arguments, consumed in recorded order, and any other call fails as unrecorded.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: Literal["live", "isolated", "recorded"]
    tool_mocks: list[EvaluationToolMock] = Field(default_factory=list, max_length=100)
    # Omitted from the serialized form unless recorded, so a live or isolated behavior keeps its stored shape and hash.
    recorded_tool_calls: list[RecordedToolCall] = Field(
        default_factory=list, max_length=200, exclude_if=lambda calls: not calls
    )

    @model_validator(mode="after")
    def unique_mocks(self) -> ToolBehavior:
        if len({mock.tool_id for mock in self.tool_mocks}) != len(self.tool_mocks) or len(
            {mock.tool_name for mock in self.tool_mocks}
        ) != len(self.tool_mocks):
            raise ValueError("Tool mocks must have unique IDs and names")
        if len(json.dumps([mock.model_dump(mode="json") for mock in self.tool_mocks]).encode()) > 1024 * 1024:
            raise ValueError("Lab tool mocks must fit within 1 MiB")
        if self.mode == "recorded" and self.tool_mocks:
            raise ValueError("Recorded tool behavior replays recorded calls, not saved mocks")
        if self.mode != "recorded" and self.recorded_tool_calls:
            raise ValueError("Recorded tool calls require recorded tool behavior")
        recorded = [call.model_dump(mode="json") for call in self.recorded_tool_calls]
        if len(json.dumps(recorded).encode()) > RECORDED_TOOL_CALLS_MAX_BYTES:
            raise ValueError("Recorded tool results must fit within 1 MiB")
        return self


def blocks_live_tool(mode: str, tool: Any) -> bool:
    if mode not in {"live", "isolated"}:
        raise ValueError("Invalid tool effects mode")
    return mode == "isolated" and tool.side_effects != "none"


def tool_output_schema(tool: Any) -> dict[str, Any] | None:
    mcp = getattr(tool, "mcp_config", None)
    if mcp is not None:
        return mcp.output_schema
    if tool.func is None:
        return None
    try:
        annotation = get_type_hints(tool.func).get("return")
        if annotation is None:
            return None
        schema = TypeAdapter(annotation).json_schema()
    except (NameError, PydanticInvalidForJsonSchema, PydanticSchemaGenerationError, TypeError):
        return None
    # A bare dict/Any has no fields for a values editor, but is still valid JSON.
    return schema


def tool_contract_hash(tool: Any) -> str:
    mcp = getattr(tool, "mcp_config", None)
    contract = {
        "input": tool.input_schema_openai,
        "output": tool_output_schema(tool),
        "mcp": [mcp.server_id, mcp.remote_tool_name, mcp.tool_digest] if mcp is not None else None,
    }
    return sha256(json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_tool_mock(mock: EvaluationToolMock, tool: Any) -> None:
    if mock.tool_id != str(tool.id) or mock.tool_name != tool.name or mock.contract_hash != tool_contract_hash(tool):
        raise ValueError(f"Saved mock for {mock.tool_name!r} no longer matches the tool. Update it before running.")
    schema = tool_output_schema(tool)
    response = mock.response
    if getattr(tool, "mcp_config", None) is not None:
        if tool.mcp_config.catalog_status != "active":
            raise ValueError("Saved MCP response requires an active tool catalog entry")
        try:
            CallToolResult.model_validate(response, strict=True)
        except ValidationError as exc:
            raise ValueError("MCP mock response has an invalid result envelope") from exc
        if not isinstance(response, dict) or not isinstance(response.get("content"), list):
            raise ValueError("MCP mocks must preserve the result content envelope")
        if schema is not None:
            if "structuredContent" not in response:
                raise ValueError("MCP mock is missing structuredContent")
            response = response["structuredContent"]
    if schema is not None:
        validator = validator_for(schema)
        validator.check_schema(schema)
        try:
            validator(schema, registry=Registry()).validate(response)
        except Unresolvable as exc:
            raise ValueError("Mock output validation requires a self-contained tool schema") from exc


def find_tool_mock(mocks: list[dict[str, Any]], tool: Any) -> EvaluationToolMock | None:
    # Match either identity so a renamed/replaced tool fails closed rather than running live.
    for raw in mocks:
        mock = EvaluationToolMock.model_validate(raw)
        if mock.tool_id == str(tool.id) or mock.tool_name == tool.name:
            validate_tool_mock(mock, tool)
            return mock
    return None
