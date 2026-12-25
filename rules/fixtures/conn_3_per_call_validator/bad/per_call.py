from pydantic import TypeAdapter

from agentflow_core.mcp_contract import mcp_schema_validator


class Answer:
    pass


def parse(payload: object) -> dict[str, Answer]:
    return TypeAdapter(dict[str, Answer]).validate_python(payload)  # expect: CONN-3/per-call-validator


class Tool:
    def __init__(self, schema: dict) -> None:
        self.schema = schema

    def validate(self, args: dict) -> None:
        mcp_schema_validator(self.schema).validate(args)  # expect: CONN-3/per-call-validator
