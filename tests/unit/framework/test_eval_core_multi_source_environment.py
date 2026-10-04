"""The core environment grounds core's multi-source questions: every source a reference draws on answers the
calls a sweep of it makes, including the date-window sweeps of the mailbox and the Slack channels."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from framework.evals import dispatcher
from framework.evals.datasets import load_answered_questions
from scripts.eval.email_catalog_objects import catalog_id
from scripts.eval.meeting_catalog_objects import meeting_uuid
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher

pytestmark = [pytest.mark.unit, pytest.mark.fast]

DATASET = Path(__file__).resolve().parents[3] / "eval_datasets" / "local" / "core.json"
LAST_WEEK = {"view": "meetings", "start": "2026-07-08T00:00:00Z", "end": "2026-07-15T23:59:59Z"}
LAST_WEEK_MAIL = {"view": "messages", "start": "2026-07-08T00:00:00Z", "end": "2026-07-15T23:59:59Z"}

# scenario id -> the calls a sweep of each source makes, each with a fact the reference needs from that source.
SOURCES: dict[str, list[tuple[str, dict[str, Any], str]]] = {
    "core_multi_source_adams_picture_01": [
        ("get_account_information", {"account_id": "acc-adams-001"}, '"healthFlag": "Yellow"'),
        (
            "search_emails",
            {"view": "messages", "account_ids": ["acc-adams-001"]},
            "Urgent: Please send the SSO configuration guide today",
        ),
        (
            "read_email",
            {"email_id": catalog_id("em-adams-timeline-001")},
            "our contract renewal date is moving to October 30",
        ),
        ("read_email", {"email_id": catalog_id("em-adams-timeline-001")}, "capped at $90,000"),
        ("search_meetings", {"view": "meetings", "query": "Adams Group QBR"}, meeting_uuid("mtg-adams-001")),
        ("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-adams-001")]}, "seat-usage report covering Q1 and Q2"),
        ("search_slack_messages", {"query": "Adams Group"}, "Renewal discussion for Adams Group"),
        ("list_tasks", {"completed": False}, "Follow up on Adams Group renewal"),
    ],
    "core_multi_source_globex_latest_01": [
        ("search_slack_messages", {"query": "Globex"}, "their legal team approved the contract"),
        ("recall_memory", {"query": "Globex"}, "admin training on August 4, 2026"),
        ("search_meetings", {"view": "meetings", "query": "Globex"}, meeting_uuid("mtg-globex-call-001")),
        (
            "get_meeting",
            {"meeting_uuids": [meeting_uuid("mtg-globex-call-001")]},
            "Lisa asked for revised renewal terms",
        ),
        ("get_account_information", {"account_id": "acc-globex-001"}, '"renewalDate": "2026-12-31"'),
    ],
    "core_multi_source_owed_this_week_01": [
        ("list_tasks", {"completed": False, "offset": 2}, "Escalate blocked SSO renewal"),
        ("search_meetings", LAST_WEEK, meeting_uuid("mtg-adams-finance-001")),
        ("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-adams-001")]}, "send her a seat-usage report"),
        ("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-adams-finance-001")]}, "send the final payment terms"),
        ("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-standup-0714")]}, "SSO configuration guide by July 15"),
        ("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-globex-call-001")]}, "CFO reviews the renewal on July 22"),
        ("search_emails", {"view": "threads", "awaiting": "our_reply"}, "Can you confirm receipt?"),
        ("search_emails", {"view": "threads", "awaiting": "our_reply"}, "updated rollout checklist"),
    ],
    "core_multi_source_recent_act_on_01": [
        ("list_slack_channels", {}, '"id": "C002"'),
        ("get_slack_channel_history", {"channel_id": "C002"}, "(SUP-4471)"),
        ("get_slack_channel_history", {"channel_id": "C001"}, "Friday, July 17 at 13:00 UTC"),
        ("search_emails", {"view": "messages", "start": "2026-07-13T00:00:00Z"}, "Finance approval needed by Friday"),
        ("read_email_attachment", {"attachment_id": catalog_id("att-northwind-001")}, "Date signed: July 10, 2026"),
        ("get_opportunity_information", {"opportunity_id": "opp-northwind-renewal-001"}, '"stage": "Prospecting"'),
    ],
    "core_multi_source_prep_tomorrow_01": [
        (
            "search_meetings",
            {"view": "meetings", "start": "2026-07-16T00:00:00Z", "end": "2026-07-17T00:00:00Z"},
            "Globex Q3 Review",
        ),
        ("search_slack_messages", {"query": "standup"}, "no standup tomorrow"),
        ("get_account_information", {"account_id": "acc-globex-001"}, '"healthFlag": "Green"'),
        ("recall_memory", {"query": "Globex training dates"}, "end-user training on August 6, 2026"),
    ],
    "core_multi_source_account_activity_01": [
        ("search_emails", LAST_WEEK_MAIL, "New procurement contact at Acme"),
        ("search_emails", LAST_WEEK_MAIL, "Northwind Trading renewal timeline"),
        ("search_meetings", LAST_WEEK, "Globex Renewal Call"),
        ("get_slack_channel_history", {"channel_id": "C002"}, "Acme Corp escalated"),
        ("get_slack_channel_history", {"channel_id": "C002"}, "Spoke with Lisa Hammond at Globex"),
    ],
}


@pytest.fixture(autouse=True)
def _in_memory_environment(monkeypatch: pytest.MonkeyPatch):
    dispatcher.reset_eval_environment_runtime_for_testing()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


async def _dispatch(tool_name: str, arguments: dict[str, Any]) -> Any:
    return await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=f"multi-source-{tool_name}",
        tool_name=tool_name,
        arguments=arguments,
    )


def test_core_packages_the_six_grounded_multi_source_questions():
    """Fails when a multi-source question stops being a standalone core question or loses its tags, or when
    core gains one this module does not ground in the environment."""
    scenarios = json.loads(DATASET.read_text(encoding="utf-8"))

    questions, excluded = load_answered_questions(DATASET)

    assert (len(questions), excluded) == (148, 0)
    assert sorted(
        scenario["id"] for scenario in scenarios if {"multi-source", "hard"} <= set(scenario["tags"])
    ) == sorted(SOURCES)


@pytest.mark.parametrize("scenario_id", sorted(SOURCES))
async def test_every_source_a_multi_source_reference_draws_on_returns_its_fact(scenario_id: str):
    """Fails when a source stops carrying a fact the reference requires, so the full answer would be unreachable."""
    for tool_name, arguments, fact in SOURCES[scenario_id]:
        result = await _dispatch(tool_name, arguments)
        assert fact in json.dumps(result, ensure_ascii=False), (tool_name, arguments)


# The user's own mailbox, newest first; a teammate's mail (Priya Shah's) is not in it.
OWN_MAILBOX = [
    "em-adams-ops-001",
    "em-adams-finance-001",
    "em-adams-001",
    "em-adams-fyi-001",
    "em-acme-procurement-001",
    "em-northwind-001",
    "em-budget-001",
    "em-adams-timeline-001",
    "em-acme-pricing-001",
    "em-acme-001",
    "em-acme-rollout-12",
    "em-acme-rollout-11",
    "em-acme-rollout-10",
    "em-northbridge-001",
    "em-acme-rollout-09",
    "em-acme-rollout-08",
    "em-acme-rollout-07",
    "em-acme-rollout-06",
    "em-acme-rollout-05",
    "em-acme-rollout-04",
    "em-acme-rollout-03",
    "em-acme-rollout-02",
    "em-acme-rollout-01",
]


@pytest.mark.parametrize(
    ("arguments", "email_keys"),
    [
        ({"view": "messages"}, OWN_MAILBOX),
        ({"view": "messages", "start": "2026-07-13T00:00:00Z", "end": "2026-07-15T23:59:59Z"}, OWN_MAILBOX[:6]),
    ],
)
async def test_mailbox_listing_without_a_keyword_returns_the_inbox_in_the_calls_date_window(
    arguments: dict[str, Any], email_keys: list[str]
):
    """Fails when a keyword-free search_emails call answers with a single default email: a "what came in the last
    two days" sweep then saw one email instead of the six from July 13 to 15."""
    result = await _dispatch("search_emails", arguments)

    assert ([email["email_id"] for email in result["emails"]], result["returned"]) == (
        [catalog_id(key) for key in email_keys],
        len(email_keys),
    )


async def test_channel_history_returns_the_channels_messages_newest_first():
    """Fails when get_slack_channel_history is refused: a sweep of recent Slack then depends on guessing the
    keywords of messages it has not seen."""
    result = await _dispatch("get_slack_channel_history", {"channel_id": "C002"})

    assert (result["conversation_id"], [(message["user"], message["timestamp"]) for message in result["messages"]]) == (
        "C002",
        [("Marcus Lee", "2026-07-15T07:30:00+00:00"), ("Priya Shah", "2026-07-14T17:05:00+00:00")],
    )
