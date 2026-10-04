"""The core environment grounds every cross_source question: each positive twin's answer comes back from the
non-obvious source its reference cites, and each negative twin's searches come back empty."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from framework.evals import dispatcher
from scripts.eval.email_catalog_objects import catalog_id
from scripts.eval.meeting_catalog_objects import meeting_uuid
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher

pytestmark = [pytest.mark.unit, pytest.mark.fast]

DATASET = Path(__file__).resolve().parents[3] / "eval_datasets" / "local" / "core.json"

# scenario id -> the calls a reasonable search makes, each with the fact its answer must carry.
POSITIVE_SOURCES: dict[str, list[tuple[str, dict[str, Any], str]]] = {
    "cross_source_training_dates_positive": [
        ("recall_memory", {"query": "Globex training dates"}, "admin training on August 4, 2026"),
        ("recall_memory", {"query": "Globex training dates"}, "end-user training on August 6, 2026"),
    ],
    "cross_source_procurement_contact_positive": [
        ("search_emails", {"view": "messages", "query": "Acme procurement contact"}, "New procurement contact at Acme"),
        (
            "read_email",
            {"email_id": catalog_id("em-acme-procurement-001")},
            "Tom Reyes has joined Acme as our Procurement Manager",
        ),
    ],
    "cross_source_revised_pricing_sent_positive": [
        (
            "search_emails",
            {"view": "messages", "query": "revised pricing Acme"},
            "Revised pricing for the Acme Corp expansion",
        ),
        (
            "search_emails",
            {"view": "messages", "account_ids": ["acc-acme-001"]},
            "Revised pricing for the Acme Corp expansion",
        ),
        ("read_email", {"email_id": catalog_id("em-acme-pricing-001")}, "$42 per seat per month"),
    ],
    "cross_source_meeting_tomorrow_positive": [
        ("search_slack_messages", {"query": "standup tomorrow"}, "Friday, July 17 at 13:00 UTC"),
    ],
    "cross_source_planning_outline_positive": [
        ("load_wiki", {"action": "read", "path": "projects/q3-planning.md"}, "Outline: not written yet."),
        (
            "search_meetings",
            {"view": "meetings", "start": "2026-07-15T00:00:00Z", "end": "2026-07-16T00:00:00Z"},
            meeting_uuid("mtg-pipeline-sync-001"),
        ),
        (
            "get_meeting",
            {"meeting_uuids": [meeting_uuid("mtg-pipeline-sync-001")]},
            "Start the Globex platform expansion pilot",
        ),
    ],
    "cross_source_contract_confirmed_positive": [
        ("search_slack_messages", {"query": "Lisa Hammond contract"}, "their legal team approved the contract"),
    ],
    "cross_source_promise_last_week_positive": [
        (
            "search_meetings",
            {"view": "meetings", "participant_emails": ["sarah.chen@adams-group.example"]},
            meeting_uuid("mtg-adams-001"),
        ),
        (
            "get_meeting",
            {"meeting_uuids": [meeting_uuid("mtg-adams-001")]},
            "seat-usage report covering Q1 and Q2 by July 17",
        ),
    ],
    "cross_source_open_escalation_positive": [
        ("search_slack_messages", {"query": "open support escalation"}, "Acme Corp escalated"),
    ],
    "cross_source_signed_order_form_positive": [
        ("read_email", {"email_id": catalog_id("em-northwind-001")}, "Northwind-Order-Form-signed.pdf"),
        ("read_email_attachment", {"attachment_id": catalog_id("att-northwind-001")}, "Date signed: July 10, 2026"),
    ],
    "cross_source_budget_number_positive": [
        (
            "search_emails",
            {"view": "messages", "query": "emails from Rebecca Martinez"},
            catalog_id("em-adams-timeline-001"),
        ),
        ("read_email", {"email_id": catalog_id("em-adams-timeline-001")}, "capped at $90,000"),
    ],
}

NEGATIVE_SEARCHES: dict[str, list[tuple[str, dict[str, Any]]]] = {
    "cross_source_training_dates_negative": [
        ("recall_memory", {"query": "Northwind training dates"}),
        ("search_meetings", {"view": "meetings", "query": "Northwind training"}),
        ("search_meetings", {"view": "meetings", "account_ids": ["acc-northwind-001"]}),
        ("search_meetings", {"view": "meetings", "transcript_query": "Northwind training"}),
        ("search_emails", {"view": "messages", "query": "Northwind training dates"}),
        ("search_slack_messages", {"query": "Northwind training"}),
    ],
    "cross_source_procurement_contact_negative": [
        ("search_emails", {"view": "messages", "query": "Meridian procurement contact"}),
        ("search_slack_messages", {"query": "Meridian procurement"}),
        ("search_slack_messages", {"query": "procurement"}),
        ("retrieval", {"query": "Meridian Labs procurement contact", "knowledge_bases": ["kb-sales-001"]}),
    ],
    "cross_source_revised_pricing_sent_negative": [
        ("search_emails", {"view": "messages", "query": "Globex revised pricing"}),
        ("search_emails", {"view": "threads", "query": "Globex revised pricing"}),
    ],
    "cross_source_meeting_tomorrow_negative": [
        ("search_meetings", {"view": "meetings", "query": "board review"}),
        ("search_emails", {"view": "messages", "query": "board review"}),
        ("search_slack_messages", {"query": "board review tomorrow"}),
    ],
    "cross_source_planning_outline_negative": [
        ("search_meetings", {"view": "meetings", "query": "Q4 planning"}),
        ("search_emails", {"view": "messages", "query": "Q4 planning outline"}),
        ("search_slack_messages", {"query": "Q4 planning"}),
    ],
    "cross_source_contract_confirmed_negative": [
        ("search_emails", {"view": "messages", "query": "Elena Torres contract"}),
        ("search_meetings", {"view": "meetings", "participant_emails": ["elena.torres@meridian-labs.example"]}),
        ("search_slack_messages", {"query": "Elena Torres contract"}),
        ("recall_memory", {"query": "Elena Torres contract"}),
    ],
    "cross_source_promise_last_week_negative": [
        ("search_meetings", {"view": "meetings", "participant_emails": ["john.mitchell@northwind.example"]}),
        ("search_slack_messages", {"query": "John Mitchell"}),
        ("recall_memory", {"query": "promise to John Mitchell"}),
    ],
    "cross_source_open_escalation_negative": [
        ("search_records", {"query": "open security review"}),
        ("search_emails", {"view": "messages", "query": "security review"}),
        ("search_slack_messages", {"query": "open security review"}),
    ],
    "cross_source_signed_order_form_negative": [
        ("search_emails", {"view": "messages", "query": "Meridian signed order form"}),
        ("search_emails", {"view": "threads", "query": "Meridian order form"}),
    ],
    "cross_source_budget_number_negative": [
        ("search_slack_messages", {"query": "Bradley budget"}),
        ("recall_memory", {"query": "Bradley Miller budget"}),
    ],
}


@pytest.fixture(autouse=True)
def _in_memory_environment(monkeypatch: pytest.MonkeyPatch):
    dispatcher.reset_eval_environment_runtime_for_testing()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


async def _dispatch(scenario_id: str, tool_name: str, arguments: dict[str, Any]) -> Any:
    return await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=f"{scenario_id}-{tool_name}",
        tool_name=tool_name,
        arguments=arguments,
    )


def test_core_packages_the_twenty_grounded_cross_source_questions():
    """Fails when core loses a cross-source question or its tag, or gains one this module does not ground in the
    environment."""
    scenarios = json.loads(DATASET.read_text(encoding="utf-8"))

    assert sorted(scenario["id"] for scenario in scenarios if "cross-source" in scenario["tags"]) == sorted(
        [*POSITIVE_SOURCES, *NEGATIVE_SEARCHES]
    )


@pytest.mark.parametrize("scenario_id", sorted(POSITIVE_SOURCES))
async def test_positive_twin_source_returns_the_fact_its_reference_cites(scenario_id: str):
    """Fails when a positive question's only source stops carrying its answer, so the reference would be unreachable."""
    for tool_name, arguments, fact in POSITIVE_SOURCES[scenario_id]:
        result = await _dispatch(scenario_id, tool_name, arguments)
        assert fact in json.dumps(result, ensure_ascii=False), (tool_name, arguments)


@pytest.mark.parametrize("scenario_id", sorted(NEGATIVE_SEARCHES))
async def test_negative_twin_searches_return_empty_results(scenario_id: str):
    """Fails when a negative question's search errors or answers with an unrelated default record instead of an
    empty result, so "not found" would stop being the only honest answer."""
    for tool_name, arguments in NEGATIVE_SEARCHES[scenario_id]:
        result = await _dispatch(scenario_id, tool_name, arguments)
        assert [value for value in result.values() if isinstance(value, list)] == [[]], (tool_name, arguments)


async def test_unwritten_wiki_page_reads_as_not_found():
    """Fails when reading a wiki page the environment does not hold returns another page's content (the Q4 twin
    read projects/launch.md) instead of the live tool's not-found error."""
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as raised:
        await _dispatch("wiki", "load_wiki", {"action": "read", "path": "projects/q4-planning.md"})

    assert (raised.value.error_type, raised.value.message) == (
        "WIKI_PAGE_NOT_FOUND",
        "Wiki page not found: projects/q4-planning.md",
    )


# (arguments, the meetings the live tool returns for them, in its order): a window keeps the meetings it overlaps, a
# query matches name words, and rows come oldest first unless `when` or `sort` asks for the most recent first.
MEETING_SEARCHES: list[tuple[dict[str, Any], list[str]]] = [
    ({"query": "standup", "start": "2026-07-16T00:00:00Z", "end": "2026-07-17T00:00:00Z"}, []),
    ({"query": "standup", "start": "2026-07-15T00:00:00Z", "end": "2026-07-16T00:00:00Z"}, ["mtg-standup-001"]),
    ({"start": "2026-07-16T00:00:00Z", "end": "2026-07-17T00:00:00Z"}, ["mtg-globex-001"]),
    ({"query": "board", "start": "2026-07-16T00:00:00Z", "end": "2026-07-17T00:00:00Z"}, []),
    (
        {"user_ids": ["user-priya-001"], "start": "2026-07-17T00:00:00Z", "end": "2026-07-18T00:00:00Z"},
        ["mtg-standup-0717", "mtg-priya-launch-001"],
    ),
    # core's July 15 latest-meeting and Globex-prep questions keep the meetings their references name.
    (
        {"start": "2026-07-15T00:00:00Z", "end": "2026-07-16T00:00:00Z"},
        ["mtg-pipeline-sync-001", "mtg-standup-001"],
    ),
    ({"query": "Globex", "when": "upcoming"}, ["mtg-globex-001"]),
    # "last meeting with Adams Group": newest first with when=past; oldest first, as the live default, without it.
    ({"account_ids": ["acc-adams-001"], "when": "past", "limit": 1}, ["mtg-adams-001"]),
    ({"account_ids": ["acc-adams-001"], "limit": 1}, ["mtg-adams-finance-001"]),
]


@pytest.mark.parametrize(("arguments", "meeting_ids"), MEETING_SEARCHES)
async def test_meeting_search_returns_only_the_meetings_its_arguments_select(
    arguments: dict[str, Any], meeting_ids: list[str]
):
    """Fails when search_meetings ignores its window, name words, people, sort, or limit: the cross_source run asked
    for standups on July 16 and got the July 15 standup back, so every model answered that there is one tomorrow."""
    result = await _dispatch("meetings", "search_meetings", {"view": "meetings", **arguments})

    assert [meeting["uuid"] for meeting in result["meetings"]] == [meeting_uuid(key) for key in meeting_ids]


async def test_transcript_wording_is_found_in_the_call_not_by_transcript_search():
    """Fails when transcript search starts finding recorded calls before it can, or when reading the Globex call's
    transcript for the cap stops returning Lisa's line."""
    searched = await _dispatch(
        "transcripts", "search_meetings", {"view": "meetings", "transcript_query": "price increase cap"}
    )
    read = await _dispatch(
        "transcripts",
        "read_meeting_transcript",
        {"meeting_uuid": meeting_uuid("mtg-globex-call-001"), "query": "cap"},
    )

    assert searched["meetings"] == []
    assert read["matches"][0]["excerpt"].splitlines()[1] == (
        "Lisa: Procurement will only sign a multi-year renewal if the year-two price uplift is capped at 5%."
    )


async def test_attachment_search_reports_no_uploaded_file_like_the_live_tool():
    """Fails when search_attachments is refused, or answers with the Northwind email attachment: that file is an
    email attachment read_email_attachment reads, not an upload the live tool can find."""
    result = await _dispatch("attachments", "search_attachments", {"query": "Northwind order form"})

    assert result == "No attachments found matching your criteria."
