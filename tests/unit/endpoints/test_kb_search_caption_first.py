"""Caption-first wiring at the chat KB-search boundary.

``_search_knowledge_bases_best_effort`` must embed the *caption-enriched* query
when a turn carries image attachments, and the plain text otherwise. The caption
LLM call is mocked deterministically via ``build_retrieval_query_text``.
"""

import pytest

from app.endpoints import chat_preparation as chat_preparation_module
from app.endpoints.shared import BaseAgentRequest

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

    async def _fake_search(*, kb_ids, params, limit):
        captured["query"] = params.query
        captured["kb_ids"] = kb_ids
        return {"results": [{"id": "r1"}], "total_results": 1}

    monkeypatch.setattr(chat_preparation_module, "search_knowledge_bases_by_ids", _fake_search)
    return captured


async def test_image_caption_is_embedded_in_kb_search_query(monkeypatch, _capture_search):
    async def _fake_build(message, image_contents, *, model):
        assert image_contents == [_image_content()]
        return f"{message}\n\n[image: a revenue bar chart]"

    monkeypatch.setattr(chat_preparation_module, "build_retrieval_query_text", _fake_build)

    outcome = await chat_preparation_module._search_knowledge_bases_best_effort(
        _request(attachment_ids=[TEST_ATTACHMENT_ID]),
        ["kb-1"],
        conversation_history_for_rewrite=None,
        automatic_kb_search=True,
        image_contents=[_image_content()],
        failure_label="KB search",
    )

    assert outcome.results == {"results": [{"id": "r1"}], "total_results": 1}
    assert _capture_search["query"] == "what does this show?\n\n[image: a revenue bar chart]"


async def test_text_only_query_searches_with_plain_message(monkeypatch, _capture_search):
    async def _fake_build(message, image_contents, *, model):
        assert image_contents == []
        return message

    monkeypatch.setattr(chat_preparation_module, "build_retrieval_query_text", _fake_build)

    await chat_preparation_module._search_knowledge_bases_best_effort(
        _request(message="quarterly revenue"),
        ["kb-1"],
        conversation_history_for_rewrite=None,
        automatic_kb_search=True,
        image_contents=None,
        failure_label="KB search",
    )

    assert _capture_search["query"] == "quarterly revenue"
