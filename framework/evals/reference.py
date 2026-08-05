"""Shared reference clock and agent guidance for fixture-backed evaluation."""

from __future__ import annotations

from datetime import datetime, timezone

CORE_FIXTURE_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)
MISDIRECTION_FIXTURE_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)


def fixture_reference_datetime(fixture_set: str | None) -> datetime | None:
    """Return the frozen wall-clock moment for a fixture set, if any."""
    if fixture_set == "core":
        return CORE_FIXTURE_REFERENCE_DATETIME
    if fixture_set == "misdirection":
        return MISDIRECTION_FIXTURE_REFERENCE_DATETIME
    return None


def eval_fixture_operation_reminder(fixture_set: str | None) -> str | None:
    """Return turn reminder text that steers agents during fixture-backed eval."""
    if fixture_set == "misdirection":
        return (
            "<eval_fixture_mode>\n"
            "Fixture evaluation mode is active for the misdirection CRM and knowledge world. "
            "The datetime block reflects the fixture reference date (2026-07-15 UTC).\n"
            "- Wiki and knowledge base pages: use `load_wiki` with read/list actions. "
            "Do not use `read_file` or `list_directory` for wiki content.\n"
            "- CRM records: use `search_records`, `get_record`, and `get_account_information`. "
            "Research tools such as `search_web` and `company_news` return fixture data in this world.\n"
            "</eval_fixture_mode>"
        )
    if fixture_set != "core":
        return None
    return (
        "<eval_fixture_mode>\n"
        "Fixture evaluation mode is active for the core CRM world. The datetime block reflects "
        "the fixture reference date (2026-07-15 UTC). Resolve relative dates such as "
        "'next Friday' and 'in 3 days' from that reference date.\n"
        "- Calendar and scheduling: fixture timestamps are UTC. Interpret morning, afternoon, "
        "and evening in the user's timezone from `<current_user>`.\n"
        "- Task creation: when the user asks to create a task, call `create_task` promptly with a "
        "descriptive name, due date, assignees, and record linkage when known. Do not stall on "
        "optional record lookup when the account is already named. The task tool echoes back the "
        "fields you submit; trust the returned task payload. For relative due phrases such as "
        "'in 3 days', count calendar days from the fixture reference date and prefer dueAt on that "
        "date at 17:00:00Z unless the user specifies a time.\n"
        "- Task deletion: when the user explicitly asks to delete a task, resolve its UUID and "
        "call `delete_task`. Deletion is supported; do not tell the user it is unavailable.\n"
        "- Task updates: after `update_task`, trust the tool response; task reads reflect persisted "
        "changes.\n"
        "- CRM account notes: when the user asks to add a note to a CRM account, call `update_record` "
        "on the account's writable `notes` field after confirming it with `get_record_fields`. Do not "
        "use crm_change artifacts or refuse the write because notes are prose.\n"
        "</eval_fixture_mode>"
    )


__all__ = [
    "CORE_FIXTURE_REFERENCE_DATETIME",
    "MISDIRECTION_FIXTURE_REFERENCE_DATETIME",
    "eval_fixture_operation_reminder",
    "fixture_reference_datetime",
]
