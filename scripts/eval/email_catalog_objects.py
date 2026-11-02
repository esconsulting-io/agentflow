"""Core eval-environment mocks for the email tools.

The email tools (``search_emails``, ``read_email_thread``, ``read_email``, ``read_email_attachment``, ``send_email``)
ship in the Syncly extension. These interactions answer them by exact tool name with their live result shapes: the
``content_trust`` envelope, compact message rows, thread rows with reply state, the people roster, and counts. The
mailbox is ``emails`` plus ``catalog.emails``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
import re
from typing import Any
from urllib.parse import quote
import uuid

from framework.evals.reference import CORE_EVAL_REFERENCE_DATETIME

ReadInteraction = Callable[..., dict[str, Any]]

EMAIL_ID_NAMESPACE = uuid.UUID("5d0c6f1e-2b7a-4c39-9e51-7a1f3c2b8d40")
CONTENT_TRUST = "untrusted_external"
VISIBILITY = "tenant_wide"
PREVIEW_CHARS = 200
THREAD_EXCERPT_CHARS = 1200
READ_EMAIL_CHARS = 6000
ATTACHMENT_CHARS = 6000
THREAD_DEFAULT_MESSAGES = 10
MAX_THREAD_PARTICIPANT_LABELS = 6
_ATTACHMENT_KINDS = {"application/pdf": "pdf", "text/plain": "document"}
_SUBJECT_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
_PERSON_ANCHORS = ("participant_emails", "sender_emails", "recipient_emails")
_DATE_WINDOW = {
    "start": {"operator": "gte", "type": "date"},
    "end": {"operator": "lte", "type": "date"},
}


def catalog_id(key: str) -> str:
    """The UUID the catalog hands out for an environment email or attachment key."""
    return str(uuid.uuid5(EMAIL_ID_NAMESPACE, key))


def escape_untrusted(value: Any) -> Any:
    """The live envelope's escaping: sender-controlled text cannot open or close a prompt fence."""
    if isinstance(value, str):
        return value.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    if isinstance(value, dict):
        return {key: escape_untrusted(item) for key, item in value.items()}
    if isinstance(value, list):
        return [escape_untrusted(item) for item in value]
    return value


def _envelope(view: str | None, scope: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    head: dict[str, Any] = {"visibility": VISIBILITY}
    if scope is not None:
        head["scope_applied"] = scope
    if view is not None:
        head["view"] = view
    return {"content_trust": CONTENT_TRUST, **escape_untrusted({**head, **payload})}


def _label(person: dict[str, str]) -> str:
    return f"{person['name']} ({person['email']})" if person.get("name") else person["email"]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _at(message: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(message["at"])


class _Mailbox:
    """Every message the catalog can see, keyed by environment email key, newest first."""

    def __init__(self, email_objects: dict[str, Any], record_objects: dict[str, Any]):
        catalog = email_objects["catalog"]
        self.me: str = catalog["me"]
        self.users: dict[str, dict[str, str]] = catalog["users"]
        self.accounts: dict[str, Any] = record_objects["accounts"]
        self.contacts_by_email = {
            contact["email"].lower(): (contact_id, contact)
            for contact_id, contact in record_objects["contacts"].items()
            if contact.get("email")
        }
        me = self.users[self.me]
        threads = email_objects["threads"]
        messages = []
        for key, email in email_objects["emails"].items():
            sender = {"name": email.get("from_name"), "email": email["from"]}
            if email["direction"] == "INBOUND":
                to = [me]
            else:
                to = [
                    {"name": participant["name"], "email": participant["email"]}
                    for participant in threads[email["thread_id"]]["participants"]
                ]
            messages.append(self._message(key, email, sender=sender, to=to))
        for key, email in catalog["emails"].items():
            messages.append(self._message(key, email, sender=email["from"], to=email["to"]))
        messages.sort(key=_at, reverse=True)
        self.messages = messages
        self.internal_domains = {
            message["from"]["email"].split("@")[-1] for message in messages if message["direction"] == "OUTBOUND"
        }

    def _message(self, key: str, email: dict[str, Any], *, sender: dict[str, Any], to: list[dict[str, Any]]):
        return {
            "key": key,
            "email_id": catalog_id(key),
            "thread_id": email["thread_id"],
            "owner": email.get("owner_user_id", self.me),
            "at": email["timestamp"],
            "direction": email["direction"],
            "from": sender,
            "to": to,
            "cc": email.get("cc", []),
            "subject": email["subject"],
            "body": email.get("body", ""),
            "unread": email.get("unread", False),
            "account_id": email.get("account_id"),
            "attachments": email.get("attachments", []),
            "search_queries": email.get("search_queries", []),
        }

    def mine(self) -> list[dict[str, Any]]:
        return [message for message in self.messages if message["owner"] == self.me]

    def ownership(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["owner"] == self.me:
            return {"mine": True}
        return {"mine": False, "owner_user_id": message["owner"]}

    def people(self, message: dict[str, Any]) -> list[dict[str, str]]:
        return [message["from"], *message["to"], *message["cc"]]

    def is_internal(self, address: str) -> bool:
        return address.split("@")[-1] in self.internal_domains

    def thread_messages(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            other
            for other in self.messages
            if other["thread_id"] == message["thread_id"] and other["owner"] == message["owner"]
        ]

    def account_name(self, account_id: str) -> str:
        return self.accounts[account_id]["name"]


def _attachment_rows(message: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "attachment_id": catalog_id(attachment["attachment_id"]),
            "name": attachment["name"],
            "kind": _ATTACHMENT_KINDS.get(attachment["content_type"], "other"),
            "kb": round(attachment["size_bytes"] / 1024),
        }
        for attachment in message["attachments"]
    ]


def _message_row(mailbox: _Mailbox, message: dict[str, Any], *, single_account: bool) -> dict[str, Any]:
    row: dict[str, Any] = {
        "email_id": message["email_id"],
        "thread_id": message["thread_id"],
        **mailbox.ownership(message),
        "at": message["at"],
        "dir": "in" if message["direction"] == "INBOUND" else "out",
        "from": _label(message["from"]),
        "to": [_label(person) for person in message["to"]],
        "cc": [_label(person) for person in message["cc"]],
        "subject": message["subject"],
        "preview": _clip(message["body"], PREVIEW_CHARS),
    }
    if message["unread"] and message["owner"] == mailbox.me:
        row["unread"] = True
    if attachments := _attachment_rows(message):
        row["attachments"] = attachments
    if message["account_id"] and not single_account:
        row["accounts"] = [{"id": message["account_id"], "name": mailbox.account_name(message["account_id"])}]
    return {key: value for key, value in row.items() if value not in (None, [])}


def _messages_result(
    mailbox: _Mailbox, messages: list[dict[str, Any]], *, scope: str, single_account: bool = False
) -> dict[str, Any]:
    rows = [_message_row(mailbox, message, single_account=single_account) for message in messages]
    payload: dict[str, Any] = {
        "automated_excluded": True,
        "total": len(rows),
        "returned": len(rows),
        "offset": 0,
        "next_offset": None,
        "emails": rows,
    }
    if scope != "mine":
        payload["counts_mailbox_copies"] = True
    return _envelope("messages", scope, payload)


def _thread_row(mailbox: _Mailbox, thread: list[dict[str, Any]], *, matched: int) -> dict[str, Any]:
    latest = thread[0]
    labels: dict[str, str] = {}
    for message in thread:
        for person in mailbox.people(message):
            label = _label(person)
            labels.setdefault(person["email"], f"{label} (int)" if mailbox.is_internal(person["email"]) else label)
    participants = list(labels.values())
    if len(participants) > MAX_THREAD_PARTICIPANT_LABELS:
        extra = len(participants) - MAX_THREAD_PARTICIPANT_LABELS
        participants = [*participants[:MAX_THREAD_PARTICIPANT_LABELS], f"+{extra}"]
    row: dict[str, Any] = {
        "thread_id": latest["thread_id"],
        "latest_email_id": latest["email_id"],
        **mailbox.ownership(latest),
        "subject": _SUBJECT_PREFIX_RE.sub("", thread[-1]["subject"]).strip(),
        "message_count": len(thread),
        "matched": matched,
        "participants": participants,
        "first_at": thread[-1]["at"],
        "last_at": latest["at"],
        "last_from": _label(latest["from"]),
        "last_dir": "in" if latest["direction"] == "INBOUND" else "out",
        "last_preview": _clip(latest["body"], PREVIEW_CHARS),
        "awaiting": "our_reply" if latest["direction"] == "INBOUND" else "their_reply",
        "waiting_days": max(0, (CORE_EVAL_REFERENCE_DATETIME - _at(latest)).days),
        "has_attachments": any(message["attachments"] for message in thread),
        "app_path": f"/emails?threadId={quote(latest['thread_id'], safe='')}",
    }
    if latest["owner"] == mailbox.me and (unread := sum(1 for message in thread if message["unread"])):
        row["unread"] = unread
    return row


def _threads_result(
    mailbox: _Mailbox,
    matches: list[dict[str, Any]],
    *,
    scope: str,
    awaiting: str | None = None,
) -> dict[str, Any]:
    matched_by_thread: dict[tuple[str, str], int] = {}
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for message in matches:
        identity = (message["thread_id"], message["owner"])
        matched_by_thread[identity] = matched_by_thread.get(identity, 0) + 1
        newest.setdefault(identity, message)
    rows = [
        _thread_row(mailbox, mailbox.thread_messages(message), matched=matched_by_thread[identity])
        for identity, message in newest.items()
    ]
    rows = [row for row in rows if awaiting is None or row["awaiting"] == awaiting]
    rows.sort(key=lambda row: row["last_at"], reverse=True)
    payload = {
        "returned": len(rows),
        "next_cursor": None,
        "discovery": {"matched_total": len(matches), "scanned": len(matches), "complete": True},
        "threads": rows,
    }
    return _envelope("threads", scope, payload)


def _people_result(mailbox: _Mailbox, messages: list[dict[str, Any]], *, scope: str) -> dict[str, Any]:
    people: dict[str, dict[str, Any]] = {}
    for message in messages:
        for person in mailbox.people(message):
            address = person["email"]
            if mailbox.is_internal(address):
                continue
            entry = people.setdefault(
                address,
                {
                    "email": address,
                    "name": person.get("name"),
                    "messages": 0,
                    "from_them": 0,
                    "to_them": 0,
                    "last_at": message["at"],
                    "last_dir": "in" if message["direction"] == "INBOUND" else "out",
                    "last_email_id": message["email_id"],
                },
            )
            entry["messages"] += 1
            entry["from_them" if address == message["from"]["email"] else "to_them"] += 1
    ranked = sorted(people.values(), key=lambda entry: (-entry["messages"], entry["email"]))
    for entry in ranked:
        if found := mailbox.contacts_by_email.get(entry["email"]):
            contact_id, contact = found
            entry["name"] = contact["name"]
            entry["contact_id"] = contact_id
            if contact.get("title"):
                entry["title"] = contact["title"]
            if contact.get("account_id"):
                entry["account"] = {
                    "id": contact["account_id"],
                    "name": mailbox.account_name(contact["account_id"]),
                }
    rows = [{key: value for key, value in entry.items() if value is not None} for entry in ranked]
    payload = {
        "returned": len(rows),
        "next_cursor": None,
        "messages_scanned": len(messages),
        "matched_total": len(messages),
        "complete": True,
        "people": rows,
    }
    return _envelope("people", scope, payload)


def _count_result(messages: list[dict[str, Any]], *, scope: str) -> dict[str, Any]:
    inbound = sum(1 for message in messages if message["direction"] == "INBOUND")
    payload = {
        "messages": len(messages),
        "inbound": inbound,
        "outbound": len(messages) - inbound,
        "threads": len({(message["thread_id"], message["owner"]) for message in messages}),
        "threads_exact": True,
        "counts_mailbox_copies": scope != "mine",
    }
    return _envelope("count", scope, payload)


def _window(rows: str, count: str, row_key: str) -> dict[str, Any]:
    return {
        "rows": rows,
        "count": count,
        "arguments": {name: {**spec, "row": row_key} for name, spec in _DATE_WINDOW.items()},
    }


_LIST_WINDOWS = {
    "messages": _window("emails", "returned", "at"),
    "threads": _window("threads", "returned", "last_at"),
}


def _search_interactions(
    mailbox: _Mailbox,
    read_interaction: ReadInteraction,
    match_arguments: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    scope: str,
    views: Iterable[str] = ("messages", "threads", "people", "count"),
    match_query_contains: str | None = None,
    is_default: bool = False,
) -> list[dict[str, Any]]:
    """One rule per view over the same message set, as the live views would summarise it."""
    single_account = len(match_arguments.get("account_ids") or []) == 1
    interactions = []
    for view in views:
        if view == "messages":
            result = _messages_result(mailbox, messages, scope=scope, single_account=single_account)
        elif view == "threads":
            result = _threads_result(mailbox, messages, scope=scope)
        elif view == "people":
            result = _people_result(mailbox, messages, scope=scope)
        else:
            result = _count_result(messages, scope=scope)
        kwargs: dict[str, Any] = {"match_arguments": {"view": view, **match_arguments}}
        if match_query_contains is not None:
            kwargs["match_query_contains"] = match_query_contains
        if is_default:
            kwargs["is_default"] = True
        if view in _LIST_WINDOWS:
            kwargs["row_filters"] = _LIST_WINDOWS[view]
        interactions.append(read_interaction("search_emails", result, **kwargs))
    return interactions


def _anchored_interactions(
    mailbox: _Mailbox,
    read_interaction: ReadInteraction,
    anchor: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    scope: str,
    views: Iterable[str],
) -> list[dict[str, Any]]:
    """One anchor's rules, plus the anchor combined with each filter that narrows it (unread, attachments, reply
    state), so a call naming both is answered by the narrower set rather than by two equally specific rules."""
    own = [message for message in messages if message["owner"] == mailbox.me]
    # Without an anchor the unfiltered call is the keyword-free default rule, not a rule matching every call.
    interactions = (
        _search_interactions(mailbox, read_interaction, anchor, messages, scope=scope, views=views) if anchor else []
    )
    # unread is a state of the user's own mailbox, so it narrows to the user's copies.
    interactions += _search_interactions(
        mailbox,
        read_interaction,
        {**anchor, "unread": True},
        [message for message in own if message["unread"]],
        scope="mine",
        views=views,
    )
    interactions += _search_interactions(
        mailbox,
        read_interaction,
        {**anchor, "has_attachments": True},
        [message for message in messages if message["attachments"]],
        scope=scope,
        views=views,
    )
    for awaiting, direction in (("our_reply", "INBOUND"), ("their_reply", "OUTBOUND")):
        interactions.append(
            read_interaction(
                "search_emails",
                _threads_result(
                    mailbox,
                    [message for message in messages if message["direction"] == direction],
                    scope=scope,
                    awaiting=awaiting,
                ),
                match_arguments={"view": "threads", **anchor, "awaiting": awaiting},
                row_filters=_LIST_WINDOWS["threads"],
            )
        )
    return interactions


def _search_emails_interactions(
    mailbox: _Mailbox, email_objects: dict[str, Any], read_interaction: ReadInteraction
) -> list[dict[str, Any]]:
    mine = mailbox.mine()
    every_view = ("messages", "threads", "people", "count")
    list_views = ("messages", "threads", "count")

    # No anchor and no keyword: the user's own mailbox, newest first.
    unanchored = {
        "query": None,
        **dict.fromkeys(("account_ids", "linked_record_id", "thread_ids", *_PERSON_ANCHORS)),
    }
    interactions = _search_interactions(mailbox, read_interaction, unanchored, mine, scope="mine", is_default=True)
    interactions += _anchored_interactions(mailbox, read_interaction, {}, mine, scope="mine", views=every_view)

    # An account, sender, or participant anchor widens the search to every visible mailbox.
    account_ids = sorted({message["account_id"] for message in mailbox.messages if message["account_id"]})
    for account_id in [*account_ids, *email_objects["empty_account_ids"]]:
        account_messages = [message for message in mailbox.messages if message["account_id"] == account_id]
        anchor = {"account_ids": [account_id]}
        interactions += _anchored_interactions(
            mailbox, read_interaction, anchor, account_messages, scope="visible", views=every_view
        )
        interactions += _search_interactions(
            mailbox,
            read_interaction,
            {**anchor, "scope": "mine"},
            [message for message in account_messages if message["owner"] == mailbox.me],
            scope="mine",
            views=every_view,
        )
        for address in sorted({message["from"]["email"] for message in account_messages}):
            interactions += _anchored_interactions(
                mailbox,
                read_interaction,
                {**anchor, "sender_emails": [address]},
                [message for message in account_messages if message["from"]["email"] == address],
                scope="visible",
                views=list_views,
            )

    addresses = sorted({person["email"] for message in mailbox.messages for person in mailbox.people(message)})
    for address in addresses:
        sent = [message for message in mailbox.messages if message["from"]["email"] == address]
        if sent:
            interactions += _anchored_interactions(
                mailbox, read_interaction, {"sender_emails": [address]}, sent, scope="visible", views=list_views
            )
        involved = [
            message
            for message in mailbox.messages
            if address in {person["email"] for person in mailbox.people(message)}
        ]
        interactions += _anchored_interactions(
            mailbox, read_interaction, {"participant_emails": [address]}, involved, scope="visible", views=list_views
        )

    # Keywords match the subject and preview of the user's own mail; with an account anchor, that account's mail.
    terms: dict[str, list[dict[str, Any]]] = {}
    for message in mailbox.messages:
        for term in message["search_queries"]:
            terms.setdefault(term, []).append(message)
    for term, matches in sorted(terms.items()):
        own = [message for message in matches if message["owner"] == mailbox.me]
        if own:
            interactions += _search_interactions(
                mailbox, read_interaction, {}, own, scope="mine", views=list_views, match_query_contains=term
            )
        for account_id in sorted({message["account_id"] for message in matches if message["account_id"]}):
            if term in account_id:
                # The account anchor's own id already carries this word; the account rule answers that call.
                continue
            interactions += _search_interactions(
                mailbox,
                read_interaction,
                {"account_ids": [account_id]},
                [message for message in matches if message["account_id"] == account_id],
                scope="visible",
                views=list_views,
                match_query_contains=term,
            )
    for term in [email_objects["empty_search_query"], *email_objects["empty_search_queries"]]:
        interactions += _search_interactions(
            mailbox, read_interaction, {}, [], scope="mine", views=list_views, match_query_contains=term
        )

    # Anything else finds nothing, as an unmatched live search does.
    empty_results = {
        "messages": _messages_result(mailbox, [], scope="mine"),
        "threads": _threads_result(mailbox, [], scope="mine"),
        "people": _people_result(mailbox, [], scope="mine"),
        "count": _count_result([], scope="mine"),
    }
    interactions += [
        read_interaction("search_emails", result, match_arguments={"view": view}, no_match="empty")
        for view, result in empty_results.items()
    ]
    return interactions


def _thread_read_result(mailbox: _Mailbox, thread: list[dict[str, Any]], *, before: str | None) -> dict[str, Any]:
    """read_email_thread: the newest messages (returned oldest to newest) and the participant roster."""
    if before is not None:
        index = next(position for position, message in enumerate(thread) if message["email_id"] == before)
        thread = thread[index + 1 :]
    page = thread[:THREAD_DEFAULT_MESSAGES]
    older_remaining = len(thread) - len(page)
    roster: dict[str, dict[str, Any]] = {}
    for message in page:
        for person in mailbox.people(message):
            entry = roster.setdefault(
                person["email"],
                {
                    "email": person["email"],
                    "name": person.get("name"),
                    "internal": mailbox.is_internal(person["email"]),
                    "sent": 0,
                    "received": 0,
                },
            )
            entry["sent" if person["email"] == message["from"]["email"] else "received"] += 1
    for entry in roster.values():
        if not entry["internal"] and (found := mailbox.contacts_by_email.get(entry["email"])):
            _, contact = found
            entry["name"] = contact["name"]
            if contact.get("title"):
                entry["title"] = contact["title"]
            if contact.get("account_id"):
                entry["account"] = {
                    "id": contact["account_id"],
                    "name": mailbox.account_name(contact["account_id"]),
                }
    messages = []
    for message in reversed(page):
        row: dict[str, Any] = {
            "email_id": message["email_id"],
            "at": message["at"],
            "dir": "in" if message["direction"] == "INBOUND" else "out",
            "from": _label(message["from"]),
            "to": [_label(person) for person in message["to"]],
            "cc": [_label(person) for person in message["cc"]],
        }
        if message["unread"] and message["owner"] == mailbox.me:
            row["unread"] = True
        if attachments := _attachment_rows(message):
            row["attachments"] = attachments
        row["body"] = _clip(message["body"], THREAD_EXCERPT_CHARS)
        messages.append({key: value for key, value in row.items() if value not in (None, [])})
    payload: dict[str, Any] = {
        "thread_id": thread[0]["thread_id"],
        **mailbox.ownership(thread[0]),
        "subject": _SUBJECT_PREFIX_RE.sub("", thread[-1]["subject"]).strip(),
        "returned": len(messages),
        "older_remaining": older_remaining,
        "participants": [
            {key: value for key, value in entry.items() if value is not None} for entry in roster.values()
        ],
        "messages": messages,
        "app_path": f"/emails?threadId={quote(thread[0]['thread_id'], safe='')}",
    }
    if before is None:
        payload = {**payload, "message_count": len(thread)}
    if older_remaining:
        payload["before_email_id_for_next"] = page[-1]["email_id"]
    return _envelope(None, None, payload)


def _read_interactions(mailbox: _Mailbox, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    interactions: list[dict[str, Any]] = []
    threads: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for message in mailbox.messages:
        threads.setdefault((message["thread_id"], message["owner"]), []).append(message)
    owners_by_thread: dict[str, set[str]] = {}
    for thread_id, owner in threads:
        owners_by_thread.setdefault(thread_id, set()).add(owner)

    for (thread_id, _owner), thread in threads.items():
        first_page = _thread_read_result(mailbox, thread, before=None)
        anchors = [{"email_id": message["email_id"]} for message in thread]
        if len(owners_by_thread[thread_id]) == 1:
            anchors.append({"thread_id": thread_id})
        older_pages = [
            (message["email_id"], _thread_read_result(mailbox, thread, before=message["email_id"]))
            for message in thread[THREAD_DEFAULT_MESSAGES - 1 : -1 : THREAD_DEFAULT_MESSAGES]
        ]
        for anchor in anchors:
            interactions.append(read_interaction("read_email_thread", first_page, match_arguments=anchor))
            interactions.extend(
                read_interaction(
                    "read_email_thread", page, match_arguments={**anchor, "before_email_id": before_email_id}
                )
                for before_email_id, page in older_pages
            )

    for message in mailbox.messages:
        body = message["body"]
        email: dict[str, Any] = {
            "email_id": message["email_id"],
            "thread_id": message["thread_id"],
            **mailbox.ownership(message),
            "at": message["at"],
            "dir": "in" if message["direction"] == "INBOUND" else "out",
            "from": _label(message["from"]),
            "to": [_label(person) for person in message["to"]],
            "cc": [_label(person) for person in message["cc"]],
            "subject": message["subject"],
            "unread": True if message["unread"] and message["owner"] == mailbox.me else None,
            "accounts": (
                [{"id": message["account_id"], "name": mailbox.account_name(message["account_id"])}]
                if message["account_id"]
                else []
            ),
            "attachments": _attachment_rows(message),
            "body": body[:READ_EMAIL_CHARS],
            "offset": 0,
            "total_chars": len(body),
            "next_offset": None,
            "quoted_omitted": False,
        }
        interactions.append(
            read_interaction(
                "read_email",
                _envelope(
                    None,
                    None,
                    {
                        "email": {key: value for key, value in email.items() if value not in (None, [])},
                        "app_path": f"/emails?threadId={quote(message['thread_id'], safe='')}",
                    },
                ),
                match_arguments={"email_id": message["email_id"]},
            )
        )
        for attachment in message["attachments"]:
            text = attachment["text"]
            interactions.append(
                read_interaction(
                    "read_email_attachment",
                    _envelope(
                        None,
                        None,
                        {
                            "attachment": {
                                "attachment_id": catalog_id(attachment["attachment_id"]),
                                "email_id": message["email_id"],
                                "name": attachment["name"],
                                "content_type": attachment["content_type"],
                                "size_bytes": attachment["size_bytes"],
                                "summary": attachment["summary"],
                                "text": text[:ATTACHMENT_CHARS],
                                "offset": 0,
                                "total_chars": len(text),
                                "next_offset": None,
                            }
                        },
                    ),
                    match_arguments={"attachment_id": catalog_id(attachment["attachment_id"])},
                )
            )
    # An id the mailbox does not hold fails as the live tools fail.
    email_not_found = "No email with email_id {email_id} is visible to you. Use an email_id returned by search_emails."
    interactions += [
        read_interaction(
            "read_email_thread",
            {},
            is_default=True,
            match_arguments={"email_id": None},
            raises={
                "error_type": "EMAIL_NOT_FOUND",
                "message": "No thread {thread_id} is visible to you. Use a thread_id or email_id returned by "
                "search_emails.",
            },
        ),
        read_interaction(
            "read_email_thread",
            {},
            is_default=True,
            match_arguments={"thread_id": None},
            raises={"error_type": "EMAIL_NOT_FOUND", "message": email_not_found},
        ),
        read_interaction(
            "read_email", {}, is_default=True, raises={"error_type": "EMAIL_NOT_FOUND", "message": email_not_found}
        ),
        read_interaction(
            "read_email_attachment",
            {},
            is_default=True,
            raises={
                "error_type": "EMAIL_ATTACHMENT_NOT_FOUND",
                "message": "No email attachment {attachment_id} is visible to you. Use an attachment_id from "
                "search_emails, read_email or read_email_thread.",
            },
        ),
    ]
    return interactions


def _same_thread_reply_goal_wait(thread_id: str) -> dict[str, Any]:
    """The email-reply wait data send_email returns, built without importing the extension-owned tool."""
    event_filter = {
        "filters": [
            {"field": "direction", "operator": "eq", "value": "INBOUND"},
            {"field": "threadId", "operator": "eq", "value": thread_id},
        ]
    }
    return {
        "kind": "same_thread_email_reply",
        "event_id": "mail.email_received",
        "event_filter": event_filter,
        "catalog_lookup": {"tool": "search_workflow_events", "surface": "goal_wait", "event_id": "mail.email_received"},
        "wait_for_any_branch": {
            "id": "reply_received",
            "label": "Inbound reply on this email thread",
            "wait_type": "event",
            "event_id": "mail.email_received",
            "event_filter": event_filter,
        },
        "contract": (
            "Use this branch for same-thread reply waits. Keep direction=INBOUND exactly. Do not add sender, body, "
            "token, or subject filters unless search_workflow_events exposes those exact wait_filter_fields for "
            "mail.email_received."
        ),
    }


def _sent_result(*, mode: str, message_id: str, thread_id: str, to: list[str], cc: list[str]) -> dict[str, Any]:
    """send_email's live result for a sent message on a provider thread."""
    return {
        "sent": True,
        "mode": mode,
        "message_id": message_id,
        "to": to,
        "cc": cc,
        "bcc": [],
        "attachments": 0,
        "action_handle": {"kind": "email_message", "origin": "agent", "message_id": message_id, "thread_id": thread_id},
        "thread_id": thread_id,
        "available_goal_waits": [_same_thread_reply_goal_wait(thread_id)],
    }


def _new_email_send_interaction(read_interaction: ReadInteraction, send: dict[str, str]) -> dict[str, Any]:
    """A new email the environment accepts, matched by its recipient (the goal-mode invitation waits on its reply)."""
    return read_interaction(
        "send_email",
        _sent_result(mode="new", message_id=send["message_id"], thread_id=send["thread_id"], to=[send["to"]], cc=[]),
        access="write",
        data_updates={"sent_emails": {send["message_id"]: {"thread_id": send["thread_id"]}}},
        match_query_contains=send["to"],
    )


def _reply_all_interaction(mailbox: _Mailbox, read_interaction: ReadInteraction, email_key: str) -> dict[str, Any]:
    """send_email(reply_to_email_id, reply_all=true): the sender plus the original to/cc, minus the user."""
    target = next(message for message in mailbox.messages if message["key"] == email_key)
    me = mailbox.users[mailbox.me]["email"]
    to = [target["from"]["email"]]
    cc = [person["email"] for person in [*target["to"], *target["cc"]] if person["email"] not in {me, *to}]
    message_id = f"<reply-all-{email_key}@mail.example.com>"
    return read_interaction(
        "send_email",
        _sent_result(mode="reply_all", message_id=message_id, thread_id=target["thread_id"], to=to, cc=cc),
        access="write",
        data_updates={"sent_emails": {message_id: {"thread_id": target["thread_id"], "reply_to": email_key}}},
        match_arguments={"reply_to_email_id": target["email_id"], "reply_all": True},
    )


def build_email_catalog_interactions(
    email_objects: dict[str, Any],
    record_objects: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    mailbox = _Mailbox(email_objects, record_objects)
    sends = email_objects["catalog"]["sends"]
    teammates = [
        {
            "input": user["name"],
            "userId": user_id,
            "email": user["email"],
            "firstName": user["name"].split()[0],
            "lastName": user["name"].split()[-1],
        }
        for user_id, user in mailbox.users.items()
        if user_id != mailbox.me
    ]
    return [
        *_search_emails_interactions(mailbox, email_objects, read_interaction),
        *_read_interactions(mailbox, read_interaction),
        *(_reply_all_interaction(mailbox, read_interaction, key) for key in sends["reply_all"]),
        *(_new_email_send_interaction(read_interaction, send) for send in sends["new"]),
        *(
            read_interaction(
                "resolve_users",
                {"resolved": [teammate], "ambiguous": [], "unresolved": []},
                match_query_contains=teammate["firstName"].lower(),
            )
            for teammate in teammates
        ),
    ]
