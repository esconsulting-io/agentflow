# path: agentflow_core/services/example_service.py
from typing import Annotated, Any, TypeAlias

from pydantic import BaseModel, Field

JsonObject: TypeAlias = Annotated[dict[str, Any], Field(strict=True)]


class Settings(BaseModel):
    region: str


def load_settings(tenant: str) -> Settings:
    return Settings(region=tenant)


def store_payload(payload: JsonObject) -> None:  # an alias is not expanded: the rule reads the written text
    return None


def counts(by_name: dict[str, int]) -> list[Any]:  # not dict[str, Any]
    return []


def _private_helper(row: dict[str, Any]) -> dict[str, Any]:  # private: not counted
    return row


class _PrivateHelper:
    def build(self, row: dict[str, Any]) -> None:  # inside a private class: not counted
        return None


def outer() -> None:
    def nested(row: dict[str, Any]) -> None:  # nested in a function: private
        return None

    nested({})


def local_variable() -> None:
    values: dict[str, Any] = {}  # a variable annotation, not a signature
    del values
