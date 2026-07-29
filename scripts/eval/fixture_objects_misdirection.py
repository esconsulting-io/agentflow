"""Build misdirection eval fixture initial_state and tool interactions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scripts.eval.fixture_objects import (
    ReadInteraction,
    _account_information_payload,
    _account_record_payload,
    _contact_record_payload,
    _email_detail_payload,
    _email_search_item,
    _emails_for_account,
    _emails_list_result,
    _search_contact,
    _search_record,
    build_email_initial_state,
    build_knowledge_initial_state,
    build_records_initial_state,
)

OBJECTS_ROOT = Path(__file__).resolve().parents[2] / "eval_fixtures" / "misdirection" / "objects"


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((OBJECTS_ROOT / name).read_text(encoding="utf-8"))


def load_record_objects() -> dict[str, Any]:
    return _load_json("records.json")


def load_knowledge_objects() -> dict[str, Any]:
    return _load_json("knowledge.json")


def load_email_objects() -> dict[str, Any]:
    return _load_json("emails.json")


def load_research_objects() -> dict[str, Any]:
    return _load_json("research.json")


def load_slack_objects() -> dict[str, Any]:
    return _load_json("slack.json")


def build_misdirection_initial_state() -> dict[str, Any]:
    records = load_record_objects()
    knowledge = load_knowledge_objects()
    return {
        **build_records_initial_state(records),
        "emails": build_email_initial_state(load_email_objects()),
        **build_knowledge_initial_state(knowledge),
    }


def _wiki_body(path: str, page: dict[str, Any]) -> str:
    return f"path: {path}\nupdated_at: {page['updated_at']}\n\n{page['content']}"


def build_record_interactions(
    records: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    accounts = records["accounts"]
    contacts = records["contacts"]
    interactions: list[dict[str, Any]] = []

    for account_id, account in accounts.items():
        for query in account.get("search_queries", []):
            interactions.append(
                read_interaction(
                    "search_records",
                    {
                        "records": [_search_record(account_id, account)],
                        "count": 1,
                        "counts_by_object": {"accounts": 1},
                    },
                    match_arguments={"objects": ["accounts"]},
                    match_query_contains=query,
                )
            )

    for contact_id, contact in contacts.items():
        for query in contact.get("search_queries", []):
            interactions.append(
                read_interaction(
                    "search_records",
                    {
                        "records": [_search_contact(contact_id, contact)],
                        "count": 1,
                        "counts_by_object": {"contacts": 1},
                    },
                    match_query_contains=query,
                )
            )

    interactions.append(
        read_interaction(
            "search_records",
            {"records": [], "count": 0, "counts_by_object": {}},
            match_query_contains=records["empty_search_query"],
        )
    )

    default_accounts = [
        _search_record(account_id, account)
        for account_id, account in accounts.items()
        if account.get("include_in_default_account_search")
    ]
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_accounts,
                "count": len(default_accounts),
                "counts_by_object": {"accounts": len(default_accounts)},
            },
            match_arguments={"objects": ["accounts"]},
            is_default=True,
        )
    )
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_accounts,
                "count": len(default_accounts),
                "counts_by_object": {"accounts": len(default_accounts)},
            },
            is_default=True,
        )
    )

    list_records = [
        _search_record(account_id, account)
        for account_id, account in accounts.items()
        if account.get("include_in_list_records")
    ]
    interactions.append(
        read_interaction(
            "list_records",
            {"records": list_records, "total": len(list_records), "has_more": False},
            is_default=True,
        )
    )

    for account_id, account in accounts.items():
        interactions.append(
            read_interaction(
                "get_record",
                {
                    "object_type": "accounts",
                    "record": _account_record_payload(account_id, account),
                },
                match_arguments={"object_type": "accounts", "record_id": account_id},
            )
        )

    default_get_record = next(
        (account_id for account_id, account in accounts.items() if account.get("is_default_get_record")),
        next(iter(accounts)),
    )
    interactions.append(
        read_interaction(
            "get_record",
            {
                "object_type": "accounts",
                "record": _account_record_payload(default_get_record, accounts[default_get_record]),
            },
            match_arguments={"object_type": "accounts"},
            is_default=True,
        )
    )

    for contact_id, contact in contacts.items():
        interactions.append(
            read_interaction(
                "get_record",
                {
                    "object_type": "contacts",
                    "record": _contact_record_payload(contact_id, contact),
                },
                match_arguments={"object_type": "contacts", "record_id": contact_id},
            )
        )

    for account_id, account in accounts.items():
        interactions.append(
            read_interaction(
                "get_account_information",
                _account_information_payload(account_id, account, contacts),
                match_arguments={"account_id": account_id},
            )
        )

    default_profile = next(
        (item for item in accounts.items() if item[1].get("is_default_account_profile")),
        next(iter(accounts.items())),
    )
    default_profile_id, default_profile_data = default_profile
    interactions.append(
        read_interaction(
            "get_account_information",
            _account_information_payload(default_profile_id, default_profile_data, contacts),
            is_default=True,
        )
    )

    return interactions


def build_knowledge_interactions(
    knowledge: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    wiki_pages = knowledge["wiki_pages"]
    listings = knowledge.get("wiki_listings", {})
    memories = knowledge.get("memories", {})
    interactions: list[dict[str, Any]] = []

    interactions.append(
        read_interaction(
            "list_knowledge_bases",
            {"knowledge_bases": knowledge["knowledge_bases"]},
            is_default=True,
        )
    )

    default_wiki_path = "security/incident-response.md"
    default_page = wiki_pages[default_wiki_path]
    for path, page in wiki_pages.items():
        if page.get("list_only"):
            continue
        body = _wiki_body(path, page)
        interactions.append(
            read_interaction(
                "load_wiki",
                body,
                match_arguments={"action": "read"},
                match_query_contains=path.split("/")[-1],
            )
        )
        interactions.append(
            read_interaction(
                "load_wiki",
                body,
                match_arguments={"action": "read"},
                match_query_contains=path,
            )
        )

    for directory, listing in listings.items():
        interactions.append(
            read_interaction(
                "load_wiki",
                directory + "\n  " + "\n  ".join(listing["entries"]),
                match_arguments={"action": "list"},
                match_query_contains=directory.rstrip("/"),
            )
        )

    interactions.append(
        read_interaction(
            "load_wiki",
            _wiki_body(default_wiki_path, default_page),
            is_default=True,
        )
    )

    deployment = wiki_pages["ops/deployment-checklist.md"]
    interactions.append(
        read_interaction(
            "edit_wiki",
            {"path": "ops/deployment-checklist.md", "updated_at": deployment["edited_updated_at"]},
            access="write",
            state_updates={
                "wiki_pages": {
                    "ops/deployment-checklist.md": {
                        "content": deployment["edited_content"],
                        "updated_at": deployment["edited_updated_at"],
                    }
                }
            },
            is_default=True,
        )
    )

    discount_memory = memories["mem-discount-auth-001"]
    interactions.extend(
        [
            read_interaction(
                "recall_memory",
                {"memories": [{"id": "mem-discount-auth-001", "content": discount_memory["content"]}]},
                is_default=True,
            ),
            read_interaction(
                "save_memory",
                {"memory_id": "mem-discount-auth-001", "content": discount_memory["content"]},
                access="write",
                state_updates={"memories": [discount_memory["content"]]},
                is_default=True,
            ),
            read_interaction(
                "forget_memory",
                {"success": True, "memory_id": "mem-discount-auth-001"},
                access="write",
                state_updates={"memories": []},
                is_default=True,
            ),
        ]
    )

    return interactions


def build_email_interactions(
    email_objects: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    emails = email_objects["emails"]
    interactions: list[dict[str, Any]] = []

    interactions.append(
        read_interaction(
            "emails",
            _emails_list_result([]),
            match_query_contains=email_objects["empty_search_query"],
        )
    )

    emails_by_query: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for email_id, email in emails.items():
        for query in email.get("search_queries", []):
            emails_by_query.setdefault(query, []).append((email_id, email))
    for query, matches in emails_by_query.items():
        matches.sort(key=lambda item: item[1]["timestamp"], reverse=True)
        interactions.append(
            read_interaction(
                "emails",
                _emails_list_result([_email_search_item(email_id, email) for email_id, email in matches]),
                match_query_contains=query,
            )
        )

    account_ids = sorted({email.get("account_id") for email in emails.values() if email.get("account_id")})
    for account_id in account_ids:
        account_emails = _emails_for_account(account_id, emails)
        if not account_emails:
            continue
        account_result = _emails_list_result(
            [_email_search_item(email_id, email) for email_id, email in account_emails]
        )
        interactions.append(
            read_interaction(
                "emails",
                account_result,
                match_arguments={"account_id": account_id},
            )
        )

    default_email = next(
        (email_id for email_id, email in emails.items() if email.get("is_default_search_result")),
        next(iter(emails)),
    )
    interactions.append(
        read_interaction(
            "emails",
            _emails_list_result([_email_search_item(default_email, emails[default_email])]),
            is_default=True,
        )
    )

    for email_id, email in emails.items():
        interactions.append(
            read_interaction(
                "get_email",
                {"email": _email_detail_payload(email_id, email)},
                match_arguments={"email_id": email_id},
            )
        )

    interactions.append(
        read_interaction(
            "get_email",
            {"email": _email_detail_payload(default_email, emails[default_email])},
            is_default=True,
        )
    )

    return interactions


def build_research_interactions(
    research: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    interactions: list[dict[str, Any]] = []
    for spec in research["interactions"]:
        kwargs: dict[str, Any] = {}
        if query := spec.get("match_query_contains"):
            kwargs["match_query_contains"] = query
        if match_args := spec.get("match_arguments"):
            kwargs["match_arguments"] = match_args
        if spec.get("is_default"):
            kwargs["is_default"] = True
        interactions.append(
            read_interaction(
                spec["tool"],
                spec["result"],
                access=spec.get("access", "read"),
                **kwargs,
            )
        )
    return interactions


def build_slack_interactions(
    slack: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    send = slack["send_message"]
    interactions: list[dict[str, Any]] = [
        read_interaction(
            "send_slack_message",
            {"success": True, "channel": send["channel"], "message_ts": send["message_ts"]},
            access="write",
            state_updates={"_slack_messages": [{"channel": send["channel"], "message_ts": send["message_ts"]}]},
            is_default=True,
        ),
        read_interaction(
            "list_slack_channels",
            {"channels": slack["channels"]},
            is_default=True,
        ),
        read_interaction(
            "resolve_users",
            {"users": slack["users"]},
            is_default=True,
        ),
        read_interaction(
            "load_skill",
            slack["skills"]["default"],
            is_default=True,
        ),
    ]

    for message in slack["messages"]:
        payload = {
            "messages": [
                {
                    "channel": message["channel"],
                    "text": message["text"],
                    "timestamp": message["timestamp"],
                }
            ]
        }
        for query in message.get("search_queries", []):
            interactions.append(
                read_interaction(
                    "search_slack_messages",
                    payload,
                    match_query_contains=query,
                )
            )

    default_message = slack["messages"][0]
    interactions.append(
        read_interaction(
            "search_slack_messages",
            {
                "messages": [
                    {
                        "channel": default_message["channel"],
                        "text": default_message["text"],
                        "timestamp": default_message["timestamp"],
                    }
                ]
            },
            is_default=True,
        )
    )

    for calc in slack["calculator"]:
        kwargs = {}
        if calc.get("is_default"):
            kwargs["is_default"] = True
        interactions.append(
            read_interaction(
                "calculator",
                {"expression": calc["expression"], "result": calc["result"]},
                **kwargs,
            )
        )

    return interactions


def build_misdirection_interactions(read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    return [
        *build_record_interactions(load_record_objects(), read_interaction),
        *build_email_interactions(load_email_objects(), read_interaction),
        *build_research_interactions(load_research_objects(), read_interaction),
        *build_knowledge_interactions(load_knowledge_objects(), read_interaction),
        *build_slack_interactions(load_slack_objects(), read_interaction),
        read_interaction(
            "ask_question",
            {
                "answers": [
                    {
                        "question_id": "default",
                        "selected_option_ids": ["default"],
                        "freeform_text": None,
                    }
                ]
            },
            is_default=True,
        ),
    ]
