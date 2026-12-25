# path: agentflow_core/services/example_service.py
from collections.abc import Callable
from typing import Any, Dict, Optional


def load_settings(tenant: str) -> dict[str, Any]:  # expect: TYPE-2/dict-any
    return {}


async def save_rows(rows: list[dict[str, Any]]) -> None:  # expect: TYPE-2/dict-any
    return None


def merge(
    base: Dict[str, Any],  # expect: TYPE-2/dict-any
    extra: Optional[Dict[str, Any]] = None,  # expect: TYPE-2/dict-any
) -> None:
    return None


def pair() -> tuple[dict[str, Any], dict[str, Any]]:  # expect: TYPE-2/dict-any, TYPE-2/dict-any
    return {}, {}


def maybe(payload: dict[str, Any] | None) -> None:  # expect: TYPE-2/dict-any
    return None


def factory(build: Callable[..., dict[str, Any]]) -> None:  # expect: TYPE-2/dict-any
    return None


class ExampleService:
    def __init__(self, config: dict[str, Any]) -> None:  # expect: TYPE-2/dict-any
        self.config = config

    async def update(self, changes: "dict[str, Any]") -> None:  # expect: TYPE-2/dict-any
        return None
