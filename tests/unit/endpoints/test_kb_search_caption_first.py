"""Caption-first wiring at the chat KB-search boundary.

``search_knowledge_bases_best_effort`` must embed the *caption-enriched* query
when a turn carries image attachments, and the plain text otherwise. The caption
LLM call is mocked deterministically via ``build_retrieval_query_text``.
"""

import pytest

from app.endpoints import chat_preparation as chat_preparation_module
from app.endpoints.shared import BaseAgentRequest
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.knowledge.query_media import RetrievalQueryText
from framework.models.kb_retrieval_options import KBRetrievalOptions, resolve_agent_retrieval_options

pytestmark = [pytest.mark.unit]

TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"


def _request(message: str = "what does this show?", attachment_ids=None) -> BaseAgentRequest:
    return BaseAgentRequest(
        message=message,
        conversation_id="conv-1",
        message_id="msg-1",
        attachment_ids=attachment_ids,
    )


def _image_content() -> dict:
    return {"content": "", "metadata": {"file_type": ".png", "url": "https://example.com/chart.png"}}


@pytest.fixture
def _capture_search(monkeypatch):
    captured: dict = {}

    async def _fake_search(*, kb_ids, query, options, conversation_history):
        captured["query"] = query
        captured["kb_ids"] = kb_ids
        return AutomaticKnowledgeSearch({"results": [{"id": "r1"}], "total_results": 1, "search_metadata": {}}, ())

    monkeypatch.setattr(chat_preparation_module, "automatic_knowledge_search", _fake_search)
    return captured


async def test_image_caption_is_embedded_in_kb_search_query(monkeypatch, _capture_search):
    async def _fake_build(message, image_contents, *, model):
        assert image_contents == [_image_content()]
        return RetrievalQueryText(f"{message}\n\n[image: a revenue bar chart]")

    monkeypatch.setattr(chat_preparation_module, "build_retrieval_query_text", _fake_build)

    outcome = await chat_preparation_module.search_knowledge_bases_best_effort(
        ["kb-1"],
        message="what does this show?",
        model=None,
        retrieval_options=resolve_agent_retrieval_options(KBRetrievalOptions(), None),
        conversation_history_for_rewrite=None,
        image_contents=[_image_content()],
        failure_label="KB search",
    )

    assert outcome.results == {"results": [{"id": "r1"}], "total_results": 1, "search_metadata": {}}
    assert _capture_search["query"] == "what does this show?\n\n[image: a revenue bar chart]"


async def test_text_only_query_searches_with_plain_message(monkeypatch, _capture_search):
    async def _fake_build(message, image_contents, *, model):
        assert image_contents == []
        return RetrievalQueryText(message)

    monkeypatch.setattr(chat_preparation_module, "build_retrieval_query_text", _fake_build)

    await chat_preparation_module.search_knowledge_bases_best_effort(
        ["kb-1"],
        message="quarterly revenue",
        model=None,
        retrieval_options=resolve_agent_retrieval_options(KBRetrievalOptions(), None),
        conversation_history_for_rewrite=None,
        image_contents=None,
        failure_label="KB search",
    )

    assert _capture_search["query"] == "quarterly revenue"
