"""A fake of the providers' model-list endpoints, installed at the provider metadata HTTP client.

``framework.llm.provider_model_access`` asks each provider which models a credential can use. This fake answers those
HTTP requests by provider host, so a test scripts what a provider lists while the real request, parsing, credential
rejection and caching run. Per provider, an answer is:

- a ``set`` of model ids: HTTP 200 with that list in the provider's own response shape;
- ``None``: HTTP 503, a provider error the probe treats as unknown;
- ``"rejected"``: HTTP 401, a rejected credential;
- an exception: raised by the HTTP call (``httpx`` errors, ``asyncio.CancelledError``);
- an async callable: awaited when the request arrives, then its result is answered as above.

A list of answers is consumed one per request; a single answer repeats.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
import inspect
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import pytest

from agentflow_core.llm import provider_model_access

ListingAnswer = set[str] | None | Literal["rejected"] | BaseException | Callable[[], Awaitable[Any]]

_PROVIDER_BY_HOST = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "api.x.ai": "xai",
    "generativelanguage.googleapis.com": "google",
    "api.cohere.com": "cohere",
    "openrouter.ai": "openrouter",
}


def _payload(provider: str, model_ids: set[str]) -> dict[str, Any]:
    if provider in {"google", "cohere"}:
        return {"models": [{"name": model_id} for model_id in sorted(model_ids)]}
    return {"data": [{"id": model_id} for model_id in sorted(model_ids)]}


class ProviderModelListing:
    """Scripted model-list answers per provider; ``calls`` counts model-list requests per provider."""

    def __init__(self, answers: Mapping[str, ListingAnswer | list[ListingAnswer]]) -> None:
        self._answers = {provider: list(a) if isinstance(a, list) else a for provider, a in answers.items()}
        self.calls: Counter[str] = Counter()
        self.headers: list[dict[str, str]] = []

    @property
    def total_calls(self) -> int:
        return sum(self.calls.values())

    def client_for(self, _url: str) -> ProviderModelListing:
        return self

    def _next_answer(self, provider: str) -> ListingAnswer:
        answer = self._answers.get(provider)
        if isinstance(answer, list):
            if not answer:
                raise AssertionError(f"unexpected extra model-list request to {provider}")
            return answer.pop(0)
        return answer

    async def get(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:  # noqa: ASYNC109
        _ = timeout
        request = httpx.Request("GET", url, headers=headers)
        if url.endswith("/api/v1/key"):
            return httpx.Response(200, json={"data": {}}, request=request)
        provider = _PROVIDER_BY_HOST[urlsplit(url).hostname or ""]
        self.calls[provider] += 1
        self.headers.append(dict(headers))
        answer = self._next_answer(provider)
        if callable(answer) and not isinstance(answer, BaseException):
            answer = answer()
            if inspect.isawaitable(answer):
                answer = await answer
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            return httpx.Response(503, request=request)
        if answer == "rejected":
            return httpx.Response(401, request=request)
        return httpx.Response(200, json=_payload(provider, set(answer)), request=request)


def install_provider_model_listing(
    monkeypatch: pytest.MonkeyPatch, answers: Mapping[str, ListingAnswer | list[ListingAnswer]]
) -> ProviderModelListing:
    listing = ProviderModelListing(answers)
    monkeypatch.setattr(provider_model_access, "get_provider_metadata_client", listing.client_for)
    return listing
