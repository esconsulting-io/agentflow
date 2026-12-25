import functools
from typing import Any

from pydantic import TypeAdapter

from agentflow_core.mcp_contract import mcp_schema_validator


class Answer:
    pass


_ANSWERS_ADAPTER = TypeAdapter(dict[str, Answer])


def parse(payload: object) -> dict[str, Answer]:
    return _ANSWERS_ADAPTER.validate_python(payload)


@functools.cache
def adapter_for(kind: type[Any]) -> TypeAdapter[Any]:
    return TypeAdapter(kind)


def field_adapter(annotation: type[Any]) -> TypeAdapter[Any]:
    return TypeAdapter(annotation)


class Tool:
    def __init__(self, schema: dict) -> None:
        self._validator = mcp_schema_validator(schema)

    def validate(self, args: dict) -> None:
        self._validator.validate(args)
