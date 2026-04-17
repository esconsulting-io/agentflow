"""Artifact registration for ``draft_email``."""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.artifacts import artifact


@artifact(
    type="draft_email",
    label="Email",
    icon="email",
    agent=MAIN_AGENT_NAME,
    actions={"sent": "sent_at"},
    streaming_status="Composing",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """
    **Email Draft:**
    `<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
    Required: to, subject, body. Optional: cc, bcc, attachments, thread_id, in_reply_to, references.
    For replies in an existing thread, include threading fields so the draft lands in the correct thread:
    - `<thread_id>provider thread ID</thread_id>` (e.g. Gmail threadId from email_threads or get_email)
    - `<in_reply_to>Message-ID of the email being replied to</in_reply_to>` (messageId from get_email)
    - `<references>space-separated Message-IDs</references>` (from email headers)
    When attachments are relevant, include attachment filenames from user-uploaded conversation files.
    Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: comma-separated names.
    To revise: add `id="art_xxx"` attribute.
    """
    body = content.get("body") or ""
    return {
        "to": content.get("to", "?"),
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": content.get("subject", "?"),
        "body_preview": body[:200] if isinstance(body, str) else "",
    }
