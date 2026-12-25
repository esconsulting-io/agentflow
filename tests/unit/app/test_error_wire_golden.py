"""Golden fixtures pin the error wire shape clients parse: REST bodies, headers and the SSE error frame (ERR-2, C25).

Any diff in ``tests/fixtures/error_wire/`` is a client-visible change: the API Contract Impact workflow fails a pull
request that edits these fixtures without the ``behaviour change`` label. Regenerate deliberately with
``AGENTFLOW_UPDATE_ERROR_GOLDENS=1 uv run pytest tests/unit/app/test_error_wire_golden.py``.
"""

import json
import os
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.main import app
from agentflow_core.streaming.event_json import create_error_event

_GOLDEN_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "error_wire"
_UPDATE = os.environ.get("AGENTFLOW_UPDATE_ERROR_GOLDENS") == "1"
# Headers clients read; everything else (content-length, CORS, security headers) is not part of the error contract.
_PINNED_HEADERS = ("content-type", "retry-after", "x-agentflow-error-code", "x-request-id")


def _assert_golden(name: str, actual: dict[str, Any]) -> None:
    path = _GOLDEN_DIR / f"{name}.golden.json"
    rendered = json.dumps(actual, indent=2, sort_keys=True) + "\n"
    if _UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    assert path.exists(), f"missing golden {path.name}; regenerate with AGENTFLOW_UPDATE_ERROR_GOLDENS=1"
    assert json.loads(path.read_text(encoding="utf-8")) == actual, f"{path.name} changed: this is a wire change"


def _rest(response) -> dict[str, Any]:
    return {
        "status": response.status_code,
        "headers": {key: response.headers[key] for key in _PINNED_HEADERS if key in response.headers},
        "body": response.json(),
    }


@pytest.fixture
def error_wire_client():
    paths: list[str] = []

    def route(path: str, exc: Exception) -> str:
        @app.get(path)
        async def _raise():
            raise exc

        paths.append(path)
        return path

    class _Payload(BaseModel):
        name: str

    @app.post("/_test/error-wire/validation")
    async def _accept(payload: _Payload) -> dict[str, str]:
        return {"name": payload.name}

    paths.append("/_test/error-wire/validation")
    yield TestClient(app, raise_server_exceptions=False), route
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) not in paths]


@pytest.mark.parametrize(
    ("name", "exc"),
    [
        ("rest_message_only", ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Agent 'support' not found.")),
        (
            "rest_with_details",
            ApiError(
                409,
                ErrorCode.TURN_IN_FLIGHT,
                "A turn is already running in this conversation.",
                {"conversation_id": "c-1"},
                retryable=True,
                headers={"Retry-After": "2"},
            ),
        ),
        ("rest_http_exception_adapter", HTTPException(403, "Not allowed.")),
        ("rest_unhandled_exception", RuntimeError("secret internal detail")),
    ],
)
def test_rest_error_wire_matches_golden(error_wire_client, name, exc):
    test_client, route = error_wire_client
    response = test_client.get(route(f"/_test/error-wire/{name}", exc), headers={"X-Request-ID": "req-golden"})

    _assert_golden(name, _rest(response))


def test_request_validation_wire_matches_golden(error_wire_client):
    test_client, _ = error_wire_client
    response = test_client.post("/_test/error-wire/validation", json={}, headers={"X-Request-ID": "req-golden"})

    _assert_golden("rest_request_validation", _rest(response))


def test_sse_error_frame_matches_golden():
    frame = create_error_event(TimeoutError("upstream timed out"), call_id="call-golden")
    # Generated per event: an opaque id and the emission time.
    frame["content"]["error_id"] = "error_<id>"
    frame["timestamp"] = "<iso8601>"
    frame["timestamp_unix"] = "<unix>"

    _assert_golden("sse_error_frame", frame)


@pytest.mark.parametrize("path", sorted(_GOLDEN_DIR.glob("rest_*.golden.json")), ids=lambda path: path.stem)
def test_rest_goldens_satisfy_the_typescript_sdk_error_parser(path):
    """agentflow-typescript-sdk (src/errors.ts, src/transport.ts extractDetail) reads the code from the
    X-AgentFlow-Error-Code header, then ``detail.error_code`` / ``detail.code``; the message from a string ``detail``,
    ``detail.message`` or the field-error list; ``request_id`` / ``retryable`` / ``retry_after_seconds`` from ``detail``
    first, then the top level. Every golden must give it the same answers as the top-level fields."""
    golden = json.loads(path.read_text(encoding="utf-8"))
    body, headers = golden["body"], golden["headers"]

    assert headers["x-agentflow-error-code"] == body["code"]
    assert headers["x-request-id"] == body["request_id"]
    detail = body["detail"]
    if isinstance(detail, str):
        assert detail == body["message"]
    elif isinstance(detail, dict):
        assert detail["error_code"] == detail["code"] == body["code"]
        assert detail["message"] == body["message"]
        # A details key named like these would shadow the top-level value in the SDK.
        for key in ("request_id", "retryable", "retry_after_seconds"):
            assert detail.get(key, body.get(key)) == body.get(key)
        assert "error" not in detail, "the SDK would render 'message: error' instead of the message"
    else:
        assert detail == body["details"]["errors"]
