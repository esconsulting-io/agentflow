"""Citation markup guardrail lifecycle over disposable PostgreSQL."""

from __future__ import annotations

import os
import time
import uuid

import pytest

from framework.guardrails.constants import CITATION_MARKUP_GUARDRAIL_ID
from framework.guardrails.execution import (
    evaluate_guardrails,
    record_guardrail_run_evaluation,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.seeding import seed_default_guardrails_for_agent
from framework.services.conversation_service import ConversationService
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_VALID_RESPONSE = (
    "Pricing changed in Q3 "
    '<cite type="web" url="https://example.com/pricing" title="Pricing"></cite>, '
    'per the uploaded deck <cite type="file" id="file-1" file="deck.pdf" />, '
    'the earlier thread <cite kind="conversation" id="conv-1" title="Q3 planning"></cite>, '
    'the policy KB <cite file="policies/refunds.md" chunk_index="2"></cite>, '
    'and an email <cite type="email" id="em-1" subject="Renewal"></cite>. '
    'A quoted ">" stays in its value: <cite type="conversation" id="conv-3" title="Q3 > Q2"></cite>. '
    'A malformed example stays in code: `<cite type="conversation" id="conv-2"></cite>`.'
)
_MALFORMED_RESPONSE = (
    'Valid <cite type="web" url="https://example.com"></cite> and '
    'id-only <cite type="conversation" id="conv-2"></cite>.'
)
_UNCLOSED = '<cite type="web" url="https://example.com"> then '
_UNTERMINATED_QUOTE = '<cite type="conversation" id="conv-4" note="unterminated title=\'Q3\'></cite>'
# Each response pairs with the expected feedback prefixes, in order.
_REJECTED_RESPONSES = (
    (
        _UNCLOSED + '<cite type="conversation" id="conv-2"></cite>.',
        ("Citation at character 0 is malformed.", f"Citation at character {len(_UNCLOSED)} is missing"),
    ),
    (
        '<cite type="conversation" id="conv-5" note="title=\'Q3\'"></cite>',
        ("Citation at character 0 is missing required attributes: title.",),
    ),
    (_UNTERMINATED_QUOTE, ("Citation at character 0 is malformed.",)),
    ('<cite type="web" title="a>b" url="https://example.com"/>', ("Citation at character 0 is malformed.",)),
    ('<cite type="web" url="https://example.com">', ("Citation at character 0 is malformed.",)),
)


@pytest.mark.asyncio
async def test_citation_markup_is_opt_in_and_blocks_missing_locators_on_the_recorded_run() -> None:
    async with disposable_guardrail_tenant("citation-markup") as (_tenant, db):
        agent = await db.upsert_agent({"name": f"Citation Guardrail {uuid.uuid4().hex}"})
        async with db.async_session_factory() as session:
            await seed_default_guardrails_for_agent(db, agent.id, session=session)
            await session.commit()

        default_plan = await resolve_guardrail_execution_plan(agent.id)
        assert CITATION_MARKUP_GUARDRAIL_ID not in {item.slug for item in default_plan.response_blocking}

        catalog = await db.get_db_guardrail(slug=CITATION_MARKUP_GUARDRAIL_ID)
        assert catalog is not None
        assert await db.assign_guardrail(agent.id, catalog["id"]) is True
        guardrails = tuple(
            item
            for item in (await resolve_guardrail_execution_plan(agent.id)).response_blocking
            if item.slug == CITATION_MARKUP_GUARDRAIL_ID
        )
        assert len(guardrails) == 1

        passed = await evaluate_guardrails(
            _VALID_RESPONSE,
            guardrails,
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
        assert passed.passed is True

        conversation = await ConversationService.create_conversation(agent_id=agent.id, title="Citation guardrail")
        run = await ConversationService.create_run(
            conversation_id=conversation.id,
            user_id="citation-guardrail-test",
        )
        started_at = time.perf_counter()
        blocked = await evaluate_guardrails(
            _MALFORMED_RESPONSE,
            guardrails,
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
        assert blocked.passed is False
        assert blocked.triggered_guardrail_ids == (CITATION_MARKUP_GUARDRAIL_ID,)
        offset = _MALFORMED_RESPONSE.index('<cite type="conversation"')
        assert len(blocked.feedback) == 1
        assert blocked.feedback[0].startswith(f"Citation at character {offset} is missing required attributes: title.")
        assert blocked.replacement_message == catalog["replacement_message"]

        for response, expected in _REJECTED_RESPONSES:
            rejected = await evaluate_guardrails(
                response,
                guardrails,
                stage="response",
                tenant=None,
                conversation_id=None,
                root_call_id=None,
                model_policy=None,
            )
            assert rejected.passed is False, response
            assert len(rejected.feedback) == len(expected), rejected.feedback
            for message, prefix in zip(rejected.feedback, expected, strict=True):
                assert message.startswith(prefix), (response, message)

        await record_guardrail_run_evaluation(
            run.id,
            guardrails,
            stage="response",
            execution_mode="blocking",
            started_at=started_at,
            evaluation=blocked,
        )
        stored = await ConversationService.get_run(run.id)
        assert stored is not None
        outcome = stored.metadata["guardrails"]["evaluations"]["response:blocking"]
        assert outcome["status"] == "blocked"
        assert outcome["guardrail_ids"] == [CITATION_MARKUP_GUARDRAIL_ID]
        assert outcome["triggered_guardrail_ids"] == [CITATION_MARKUP_GUARDRAIL_ID]
