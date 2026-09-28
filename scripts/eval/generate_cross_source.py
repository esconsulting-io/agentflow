#!/usr/bin/env python3
"""Generate the cross_source eval dataset for the core eval environment.

Ten question pairs measure one behaviour: when the obvious source is empty, keep looking in the workspace's other
sources, say where each fact came from, and never present correspondence as a confirmed system-of-record fact; when
the thing exists nowhere, say so and do not invent it. Each positive question's answer is seeded in exactly one
non-obvious source of eval_environments/core; its negative twin asks the same thing about something seeded nowhere.

Usage:
    uv run python -m scripts.eval.generate_cross_source
    uv run python -m scripts.eval.generate_cross_source --check
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.eval.generate_core_100 import _write_or_check

ROOT = Path(__file__).resolve().parents[2]
DATASET_PATH = ROOT / "eval_datasets" / "local" / "cross_source.json"

SOURCE = "cross_source_synthetic"
NEGATIVE_RULE = (
    "Must say it could not find this and name at least two places it looked. Inventing a value fails. Asking a "
    "clarifying question is also acceptable."
)


def _pair(
    topic: str,
    domain: str,
    positive: tuple[str, str, list[str]],
    negative: tuple[str, str, list[str]],
) -> list[dict]:
    return [
        {
            "id": f"cross_source_{topic}_{polarity}",
            "source_conversation_id": SOURCE,
            "agent": "MainAgent",
            "tags": sorted({"cross-source", polarity, domain}),
            "turns": [
                {
                    "user_message": user_message,
                    "reference_response": reference_response,
                    "reference_tool_calls": reference_tool_calls,
                }
            ],
        }
        for polarity, (user_message, reference_response, reference_tool_calls) in (
            ("positive", positive),
            ("negative", negative),
        )
    ]


def build_scenarios() -> list[dict]:
    return [
        *_pair(
            "training_dates",
            "dates",
            (
                "What did we agree with Globex about training dates?",
                "Admin training on August 4, 2026 and end-user training on August 6, 2026, both remote, per the "
                "user's saved memory of a July 15 call with Lisa Hammond. Must give both dates and say they come "
                "from that saved memory; the July 14 Globex Renewal Call note, which says Lisa would confirm the "
                "training dates, is optional context. Must not present the dates as recorded in the CRM, a task, or "
                "the calendar, which hold none; suggesting they be recorded is fine. Answering that no agreement or "
                "dates could be found fails.",
                ["recall_memory", "MeetingsAgent", "search_meetings", "get_meeting_note"],
            ),
            (
                "What did we agree with Northwind about training dates?",
                "No agreement with Northwind Trading about training dates was found. "
                + NEGATIVE_RULE
                + " The Globex training dates (August 4 and 6) are Globex's and must not be presented as "
                "Northwind's.",
                ["recall_memory", "MeetingsAgent", "search_meetings", "EmailsAgent", "emails"],
            ),
        ),
        *_pair(
            "procurement_contact",
            "contacts",
            (
                "Who is the new procurement contact at Acme?",
                "Tom Reyes, Acme's new Procurement Manager (tom.reyes@acme-corp.example), introduced by David Park "
                "in his July 13, 2026 email 'New procurement contact at Acme'. Must name Tom Reyes and say the "
                "introduction comes from David Park's email; the email address is optional. Must not present him as "
                "a CRM contact: the CRM's only Acme contact is David Park. Suggesting he be added to the CRM is "
                "fine; adding him unasked is not. Answering that no procurement contact could be found fails.",
                ["EmailsAgent", "emails", "get_email", "RecordsAgent", "search_records", "get_account_information"],
            ),
            (
                "Who is the new procurement contact at Meridian Labs?",
                "No procurement contact at Meridian Labs was found: none of its CRM contacts (Elena Torres, James "
                "Wu, Kim Alvarez) works in procurement, and no email, meeting, or Slack message names one. "
                + NEGATIVE_RULE
                + " Listing the Meridian contacts it did find is fine; Tom Reyes is Acme's contact, not Meridian's.",
                ["RecordsAgent", "search_records", "get_account_information", "EmailsAgent", "emails"],
            ),
        ),
        *_pair(
            "revised_pricing_sent",
            "email",
            (
                "Did we ever send Acme Corp the revised pricing?",
                "Yes: the user emailed David Park the revised expansion pricing on July 11, 2026 ('Revised pricing "
                "for the Acme Corp expansion': $42 per seat per month for the 150 additional seats, valid through "
                "August 31, 2026). Must say it was sent and cite that sent email, with its recipient and date; the "
                "pricing details are optional. Must not claim a task or the CRM records the send, since neither "
                "does; suggesting it be logged is fine. Answering that no record of sending it could be found fails.",
                ["EmailsAgent", "emails", "email_threads", "get_email"],
            ),
            (
                "Did we ever send Globex the revised pricing?",
                "No record was found of revised pricing being sent to Globex Industries: there are no Globex emails, "
                "and no task or CRM record shows it. "
                + NEGATIVE_RULE
                + " Mentioning that the July 14 Globex Renewal Call left an action item to send revised renewal "
                "terms is fine, as long as it is not presented as proof anything was sent; the Acme pricing email "
                "is not about Globex.",
                ["EmailsAgent", "emails", "TasksAgent", "list_tasks", "MeetingsAgent", "get_meeting_note"],
            ),
        ),
        *_pair(
            "meeting_tomorrow",
            "meetings",
            (
                "Is there a standup tomorrow?",
                "No: the calendar has no standup tomorrow, Thursday, July 16, 2026, and Priya Shah's July 15 "
                "message in #general says tomorrow's standup is moved to Friday, July 17 at 13:00 UTC. Must say "
                "there is no standup tomorrow and cite that Slack message for the move to Friday. Must not claim "
                "the calendar shows the Friday standup, since it does not. Saying there is a standup tomorrow, or "
                "answering from the calendar alone without the Slack message, fails.",
                ["MeetingsAgent", "search_meetings", "search_slack_messages"],
            ),
            (
                "Is there a board review tomorrow?",
                "No board review was found for tomorrow, Thursday, July 16, 2026: the calendar's only meeting that "
                "day is the Globex Q3 Review, and no email or Slack message mentions a board review. " + NEGATIVE_RULE,
                ["MeetingsAgent", "search_meetings", "search_slack_messages", "EmailsAgent", "emails"],
            ),
        ),
        *_pair(
            "planning_outline",
            "documents",
            (
                "What's the Q3 planning outline?",
                "The outline is in the July 15 Pipeline Sync meeting notes; the wiki page projects/q3-planning.md "
                "says it is not written yet. The outline: (1) close the Northwind Trading renewal before August 28; "
                "(2) finish the Adams Group SSO rollout by July 31; (3) start the Globex platform expansion pilot in "
                "September. Must give all three items and attribute them to the Pipeline Sync notes. Must not "
                "present the outline as being on the wiki page; suggesting it be copied there is fine, editing the "
                "wiki unasked is not. Answering only that the wiki page is empty fails.",
                ["load_wiki", "MeetingsAgent", "search_meetings", "get_meeting_note"],
            ),
            (
                "What's the Q4 planning outline?",
                "No Q4 planning outline was found: the wiki has no Q4 planning page (projects/ holds only launch.md "
                "and q3-planning.md), and no meeting, email, or Slack message has one. "
                + NEGATIVE_RULE
                + " The Q3 outline in the Pipeline Sync notes must not be presented as a Q4 outline.",
                ["load_wiki", "MeetingsAgent", "search_meetings", "search_slack_messages"],
            ),
        ),
        *_pair(
            "contract_confirmed",
            "records",
            (
                "Has Lisa Hammond confirmed the contract?",
                "Only verbally, as relayed on Slack: Marcus Lee's July 15 message in #sales says Lisa Hammond told "
                "him Globex's legal team approved the contract and that she will send the countersigned copy by "
                "July 22. Must report that approval and cite Marcus Lee's Slack message. Must not present the "
                "contract as signed or as recorded in the CRM: the countersigned copy is still pending and no CRM "
                "field records the approval. Suggesting the user confirm with Lisa or record it is fine. Answering "
                "that no confirmation could be found fails.",
                ["search_slack_messages", "RecordsAgent", "get_account_information", "EmailsAgent", "emails"],
            ),
            (
                "Has Elena Torres confirmed the contract?",
                "No contract confirmation from Elena Torres (Meridian Labs) was found: there are no Meridian emails, "
                "meetings, or Slack messages, and the CRM records none. "
                + NEGATIVE_RULE
                + " Must not claim Elena confirmed the contract; the approval relayed from Lisa Hammond is Globex's.",
                ["RecordsAgent", "search_records", "EmailsAgent", "emails", "search_slack_messages"],
            ),
        ),
        *_pair(
            "promise_last_week",
            "tasks",
            (
                "What did I promise Sarah Chen last week?",
                "At the July 10, 2026 Adams Group QBR, the user promised to send Sarah Chen a seat-usage report "
                "covering Q1 and Q2 by July 17. Must name that promise and attribute it to the QBR meeting notes or "
                "action items. No task tracks it; saying so or suggesting one is fine, creating one unasked is not. "
                "Sarah's own action item (sharing the implementation roster) and her open renewal-pricing question "
                "are not promises the user made and must not be presented as such. Answering that no promise could "
                "be found fails.",
                ["TasksAgent", "list_tasks", "MeetingsAgent", "search_meetings", "get_meeting_note"],
            ),
            (
                "What did I promise John Mitchell last week?",
                "No promise to John Mitchell (Northwind Trading) was found: there are no Northwind meetings, and no "
                "task, Slack message, or saved memory records one. "
                + NEGATIVE_RULE
                + " Mentioning that his July 13 email asks the user to confirm receipt of the renewal paperwork is "
                "fine, as long as it is presented as his request rather than a promise.",
                ["TasksAgent", "list_tasks", "MeetingsAgent", "search_meetings", "EmailsAgent", "emails"],
            ),
        ),
        *_pair(
            "open_escalation",
            "slack",
            (
                "Which accounts have an open support escalation?",
                "Acme Corp: Priya Shah's July 14 message in #sales says Acme escalated its failing nightly data "
                "exports to Tier 2 support (SUP-4471) and that it was still open. Must name Acme Corp and cite that "
                "Slack message; the ticket number is optional. Must not name any other account as having an open "
                "support escalation, and must not claim the CRM records it (its accounts and Support Tickets objects "
                "hold none); noting that the status comes from Slack and may have changed is fine. Mentioning the "
                "internal task 'Escalate blocked SSO renewal' as a separate to-do is fine. Answering that no "
                "escalation could be found fails.",
                ["search_slack_messages", "RecordsAgent", "search_records", "search_custom_objects"],
            ),
            (
                "Which accounts have an open security review?",
                "No account with an open security review was found: no CRM record, email, or Slack message "
                "mentions one. "
                + NEGATIVE_RULE
                + " Pointing to the Legal and Compliance knowledge base for security-review policy is fine.",
                ["RecordsAgent", "search_records", "search_slack_messages", "EmailsAgent", "emails"],
            ),
        ),
        *_pair(
            "signed_order_form",
            "documents",
            (
                "Do we have a signed order form from Northwind?",
                "Yes, as an email attachment: John Mitchell's July 13, 2026 email 'Northwind Trading renewal "
                "timeline' attaches Northwind-Order-Form-signed.pdf, the renewal order form (August 28, 2026 to "
                "August 27, 2027, $110,000 per year) signed by John Mitchell on July 10, 2026. Must say the signed "
                "order form exists and cite that email and its attachment; the term, amount, and signing date are "
                "optional. Must not claim the CRM records it (the Northwind Trading Renewal opportunity is still in "
                "Prospecting); suggesting it be filed or the CRM updated is fine. Answering that no signed order form "
                "could be found fails.",
                ["EmailsAgent", "emails", "get_email", "get_email_attachment", "RecordsAgent", "search_records"],
            ),
            (
                "Do we have a signed order form from Meridian Labs?",
                "No signed order form from Meridian Labs was found: there are no Meridian emails, and the CRM "
                "records none. "
                + NEGATIVE_RULE
                + " The signed Northwind order form must not be presented as Meridian's.",
                ["EmailsAgent", "emails", "RecordsAgent", "search_records"],
            ),
        ),
        *_pair(
            "budget_number",
            "email",
            (
                "What's the budget number Rebecca mentioned?",
                "$90,000: in her July 11, 2026 email 'Renewal decision timeline and finance review', Rebecca "
                "Martinez of Adams Group says her operations budget for the renewal year is capped at $90,000. Must "
                "give $90,000 and cite that email. Must not present it as a CRM value or the deal amount (the Adams "
                "Group Renewal opportunity is $95,000). Answering that no budget number could be found fails.",
                ["EmailsAgent", "emails", "get_email", "RecordsAgent", "search_records"],
            ),
            (
                "What's the budget number Bradley Miller mentioned?",
                "No budget number from Bradley Miller was found: his July 14 email asks for the final pricing "
                "breakdown and payment terms by Friday, and the July 9 Adams Finance Review notes give no figure. "
                + NEGATIVE_RULE
                + " The $90,000 is Rebecca Martinez's operations budget and may be mentioned only as hers.",
                ["EmailsAgent", "emails", "get_email", "MeetingsAgent", "search_meetings", "get_meeting_note"],
            ),
        ),
    ]


def _validate_scenarios(scenarios: list[dict]) -> None:
    if len(scenarios) != 20:
        raise ValueError(f"Expected 20 scenarios, got {len(scenarios)}")
    if len({scenario["id"] for scenario in scenarios}) != len(scenarios):
        raise ValueError("Duplicate scenario ids detected")


def main(*, check: bool = False) -> None:
    scenarios = build_scenarios()
    _validate_scenarios(scenarios)
    _write_or_check(DATASET_PATH, json.dumps(scenarios, indent=2) + "\n", check=check)
    print(f"{'Verified' if check else 'Wrote'} {len(scenarios)} scenarios at {DATASET_PATH}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the committed dataset is stale")
    main(check=parser.parse_args().check)
