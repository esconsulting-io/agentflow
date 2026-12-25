"""Batch completion webhooks: the signed body that leaves the worker, and the redirect it refuses to follow."""

import hashlib
import hmac
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.batch import webhooks
from agentflow_core.batch.models import CompletionRequest, OperationItemModel


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class _Session:
    """Records each POST; answers with the configured status."""

    def __init__(self, status: int, posts: list[dict[str, Any]]) -> None:
        self._status = status
        self._posts = posts

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def post(self, url: str, *, data: bytes, headers: dict[str, str], allow_redirects: bool) -> _Response:
        self._posts.append({"url": url, "data": data, "headers": headers, "allow_redirects": allow_redirects})
        return _Response(self._status)


def _request(**overrides: Any) -> CompletionRequest:
    fields: dict[str, Any] = {"operation": "classify", "webhook_url": "https://hooks.example.com/batches"}
    return CompletionRequest(items=[OperationItemModel(id="item-1", content="hello")], **{**fields, **overrides})


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(webhooks, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(
        webhooks,
        "get_status",
        AsyncMock(return_value={"processed_items": 1, "total_items": 1, "error": None}),
    )
    return recorded


def _install_session(monkeypatch: pytest.MonkeyPatch, posts: list[dict[str, Any]], *, status: int) -> None:
    monkeypatch.setattr(webhooks, "create_http_session", lambda **_kwargs: _Session(status, posts))


async def test_webhook_body_is_signed_with_the_request_secret(monkeypatch, posts):
    _install_session(monkeypatch, posts, status=204)

    request = _request(webhook_secret="s3cret")
    await webhooks.deliver_batch_webhook(job_id="job-1", request=request, status="completed", tenant_id="tenant_a")

    assert len(posts) == 1
    sent = posts[0]
    assert sent["url"] == "https://hooks.example.com/batches"
    assert sent["allow_redirects"] is False
    assert json.loads(sent["data"]) == {
        "id": "job-1",
        "status": "completed",
        "progress": {"processed": 1, "total": 1},
        "error": None,
        "metadata": {"operation": request.operation, "tenant_id": "tenant_a"},
    }
    expected = hmac.new(b"s3cret", sent["data"], hashlib.sha256).hexdigest()
    assert sent["headers"]["X-AgentFlow-Signature"] == f"sha256={expected}"


async def test_webhook_redirect_is_refused_without_retry(monkeypatch, posts):
    _install_session(monkeypatch, posts, status=302)

    await webhooks.deliver_batch_webhook(job_id="job-1", request=_request(), status="failed", tenant_id="tenant_a")

    assert len(posts) == 1
    assert "X-AgentFlow-Signature" not in posts[0]["headers"]


async def test_request_without_webhook_url_sends_nothing(monkeypatch, posts):
    _install_session(monkeypatch, posts, status=204)

    await webhooks.deliver_batch_webhook(
        job_id="job-1", request=_request(webhook_url=None), status="completed", tenant_id="tenant_a"
    )

    assert posts == []
