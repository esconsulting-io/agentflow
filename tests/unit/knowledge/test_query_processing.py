"""Query processing before a knowledge-base search: rewrite, HyDE and multi-query expansion.

The LLM service is the one replaced dependency: a scripted service registered as ``llm_service`` answers each call
by its task. Model resolution runs against a tenant policy.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from framework.knowledge.exceptions import SearchError
from framework.knowledge.query_processing import search_queries
from framework.knowledge.search_models import SearchParams
from framework.models.kb_retrieval_options import KBRetrievalOptions, resolve_agent_retrieval_options
from framework.services.service_registry import ServiceRegistry
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit]

_HISTORY = [
    {"role": "user", "content": "Can you review Acme's renewal terms?"},
    {"role": "assistant", "content": "Their renewal includes pricing changes and new term language."},
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


class _ScriptedLLM:
    """Answers the rewrite with ``rewrite``, HyDE with ``passage`` and expansion with ``variants``.

    An answer that is an exception is raised by the request instead.
    """

    def __init__(self, *, rewrite: Any = "renewal pricing terms", passage: Any = None, variants: Any = None) -> None:
        self.answers = {"rewrite": rewrite, "hyde_passage": passage, "multi_query_expansion": variants}
        self.calls: list[dict[str, Any]] = []

    async def create_chat_completion(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        response_format = kwargs["response_format"]
        call = response_format["json_schema"]["name"] if response_format else "rewrite"
        answer = self.answers[call]
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> _ScriptedLLM:
    service = _ScriptedLLM()
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", service)
    return service


@pytest.mark.asyncio
async def test_the_rewrite_becomes_the_primary_query_and_the_original_wording_is_still_searched(llm) -> None:
    prepared = await search_queries(
        SearchParams(query="what did they say about price?", enable_query_rewrite=True, conversation_history=_HISTORY)
    )

    assert prepared.primary == "renewal pricing terms"
    assert prepared.queries == ["renewal pricing terms", "what did they say about price?"]
    [call] = llm.calls
    assert call["model"] == "openai/gpt-5.4-mini"
    assert "temperature" not in call
    assert call["max_tokens"] == 120
    assert "Can you review Acme's renewal terms?" in call["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_rewrite_without_history_makes_no_call(llm) -> None:
    prepared = await search_queries(SearchParams(query="pricing", enable_query_rewrite=True, conversation_history=[]))

    assert prepared.queries == ["pricing"]
    assert llm.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query_count", [1, 5])
@pytest.mark.parametrize("rewrite", [False, True])
async def test_the_agent_query_budget_caps_overproduced_variants(llm, query_count: int, rewrite: bool) -> None:
    llm.answers["multi_query_expansion"] = json.dumps({"queries": [f"variant {i}" for i in range(10)]})
    params = resolve_agent_retrieval_options(
        KBRetrievalOptions(query_count=query_count, enable_query_rewrite=rewrite), None
    ).to_search_params(query="original", conversation_history=_HISTORY)

    prepared = await search_queries(params)

    primary = "renewal pricing terms" if rewrite else "original"
    expected = [primary] + (["original"] if rewrite else []) + [f"variant {i}" for i in range(query_count - 1)]
    assert prepared.queries == expected
    assert len(llm.calls) == int(rewrite) + int(query_count > 1)


@pytest.mark.asyncio
async def test_expansion_asks_for_strict_json_and_drops_a_repeat_of_the_query(llm) -> None:
    llm.answers["multi_query_expansion"] = json.dumps({"queries": ["Renewal Price", " ", "renewal cost"]})

    prepared = await search_queries(SearchParams(query="renewal price", enable_query_expansion=True))

    assert prepared.queries == ["renewal price", "renewal cost"]
    [call] = llm.calls
    assert call["response_format"]["type"] == "json_schema"
    assert call["response_format"]["json_schema"]["strict"] is True


@pytest.mark.asyncio
async def test_hyde_searches_the_hypothetical_passage_of_the_primary_query(llm) -> None:
    llm.answers["hyde_passage"] = json.dumps({"passage": "  Renewals are priced per seat.  "})

    prepared = await search_queries(SearchParams(query="renewal price", enable_hyde=True))

    assert prepared.queries == ["renewal price", "Renewals are priced per seat."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "answer", "message"),
    [
        (
            {"enable_query_rewrite": True, "conversation_history": _HISTORY},
            RuntimeError("rewrite provider outage"),
            "rewrite provider outage",
        ),
        ({"enable_query_rewrite": True, "conversation_history": _HISTORY}, "x" * 400, "returned 400 characters"),
        ({"enable_query_rewrite": True, "conversation_history": _HISTORY}, "", "returned no text"),
        ({"enable_hyde": True}, "plain text", "non-JSON"),
        ({"enable_hyde": True}, json.dumps({"wrong": "x"}), "has no 'passage'"),
        ({"enable_query_expansion": True}, "not json", "non-JSON"),
        ({"enable_query_expansion": True}, json.dumps({"queries": "one"}), "no query list"),
        ({"enable_query_expansion": True}, RuntimeError("expansion provider outage"), "expansion provider outage"),
    ],
)
async def test_a_failed_step_fails_the_search_instead_of_searching_the_unprocessed_query(
    llm, params: dict[str, Any], answer: Any, message: str
) -> None:
    for call in llm.answers:
        llm.answers[call] = answer

    with pytest.raises((SearchError, RuntimeError), match=message):
        await search_queries(SearchParams(query="renewal price", **params))


@pytest.mark.asyncio
async def test_a_requested_step_without_an_llm_service_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(ServiceRegistry._services, "llm_service", raising=False)

    with pytest.raises(ValueError, match="Service 'llm_service' not found"):
        await search_queries(SearchParams(query="renewal price", enable_query_expansion=True))
