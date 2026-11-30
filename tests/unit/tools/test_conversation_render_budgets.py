"""Preserve main's small-budget recall and source-ID contracts in the new renderer."""

from datetime import datetime, timezone

import pytest

from framework.agents.agent import Agent
from framework.agents.message_seq import SEQ_KEY
from framework.database.base import ConversationData, ConversationRecallMatch
from framework.memory.conversation_records import RECALL_RECORDS_PREFACE, render_conversation_recall


@pytest.mark.parametrize("title", ["Renewal", "Long title " * 40])
async def test_small_recall_budget_retains_the_source_id_and_quoted_fact(monkeypatch, title):
    async def rebuild(**_kwargs):
        return [{"role": "user", "content": "renewal is due Friday. Acknowledge only.", SEQ_KEY: 1}]

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(rebuild))
    now = datetime.now(timezone.utc)
    match = ConversationRecallMatch(
        conversation=ConversationData(
            id="conv-source", origin_type="user_chat", title=title, created_at=now, updated_at=now
        ),
        anchor_seq=1,
        score=1.0,
        snippet="renewal is due Friday",
    )

    body = await render_conversation_recall([match], max_total_chars=500, max_matches=1)

    assert len(body) <= 500
    assert body.startswith(RECALL_RECORDS_PREFACE)
    assert '[Conversation] id="conv-source"' in body
    assert "[seq:1 | User | match] renewal is due Friday. Acknowledge only." in body


async def test_recall_omits_a_final_excerpt_instead_of_truncating_its_source_id(monkeypatch):
    async def rebuild(**_kwargs):
        return [{"role": "user", "content": "renewal is due Friday" + " More context." * 20, SEQ_KEY: 1}]

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(rebuild))
    now = datetime.now(timezone.utc)
    matches = [
        ConversationRecallMatch(
            conversation=ConversationData(
                id=identity, origin_type="user_chat", title="Renewal", created_at=now, updated_at=now
            ),
            anchor_seq=1,
            score=1.0,
            snippet="renewal is due Friday",
        )
        for identity in ("conv-first", "conv-second")
    ]
    first = await render_conversation_recall(matches[:1], max_total_chars=5_000, max_matches=1)

    body = await render_conversation_recall(matches, max_total_chars=len(first) + 40, max_matches=2)

    assert body == first
