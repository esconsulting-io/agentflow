from typing import Any

from framework.artifacts import StateAction, artifact


@artifact(
    artifact_type="draft_email",
    label="Email",
    icon="email",
    actions={"sent": StateAction(timestamp_key="sent_at")},
    requires_review=True,
    review_resolves_on=["sent"],
    streaming_status="Composing",
    display_mode="canvas",
    description="An email draft the user can review, edit, and send.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Email Draft:**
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
    subject = content.get("subject") or "Untitled email"
    to_raw = content.get("to")
    to = to_raw or "?"
    return {
        "title": subject,
        "subtitle": f"To {to_raw}" if to_raw else None,
        "to": to,
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": subject,
        "body_preview": body[:200] if isinstance(body, str) else "",
    }
