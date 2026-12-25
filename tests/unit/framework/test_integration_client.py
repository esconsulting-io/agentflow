"""Exercise the shipped sandbox client against its host-call boundary on a real SugarBun worker."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from agentflow_core.tools.sandbox.sugarbun_sdk import agentflow_sandbox_virtual_modules, import_sugarbun
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.usefixtures("sugarbun_runtime")

_SCENARIOS = Path(__file__).resolve().parents[3] / "agentflow_core/sandbox/agentflow-sandbox/tests/integration_test.ts"


@pytest.fixture(scope="module")
def worker() -> Iterator[Any]:
    sugarbun = import_sugarbun()
    kit = sugarbun.bundle_source(
        _SCENARIOS.read_text(encoding="utf-8"), toolkit=True, modules=agentflow_sandbox_virtual_modules()
    )
    with sugarbun.Worker.spawn(memory_mb=128) as warm:
        warm.load(kit)
        yield warm


def _host(reply: Any, calls: list[tuple[str, Any]]) -> Callable[[str, Any], Any]:
    def host_call(name: str, payload: Any) -> Any:
        calls.append((name, payload))
        return reply

    return host_call


def test_client_delegates_the_request_and_its_authentication_to_the_host(worker) -> None:
    calls: list[tuple[str, Any]] = []
    host = _host({"status": 200, "data": {"name": "Customer"}}, calls)

    assert worker.call("client_posts_through_the_host", {}, host_call=host).value is True
    assert calls == [
        (
            "integration.request",
            {
                "integration_id": "customer_api",
                "path": "/customers",
                "options": {"method": "POST", "body": {"name": "New"}},
            },
        )
    ]


def test_client_keeps_empty_paths_and_no_content(worker) -> None:
    calls: list[tuple[str, Any]] = []

    assert worker.call("empty_path_and_no_content", {}, host_call=_host({"status": 204, "data": None}, calls)).value
    assert calls == [("integration.request", {"integration_id": "customer_api", "path": "", "options": {}})]


@pytest.mark.parametrize("path", ["https://api.example.com", "//api.example.com", "\\example", " /customers"])
def test_client_refuses_non_relative_paths_before_host_dispatch(worker, path: str) -> None:
    calls: list[tuple[str, Any]] = []

    result = worker.call("non_relative_path_is_refused", {"path": path}, host_call=_host({}, calls))

    assert result.value == "Integration requests require a relative API path"
    assert calls == []
