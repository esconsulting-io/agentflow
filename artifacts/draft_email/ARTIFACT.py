from typing import Any

from pydantic import BaseModel, ConfigDict

from framework.artifacts import StateAction, artifact
from framework.artifacts.message_attachments import MessageAttachmentContent

# Defensive cap on ``body_preview``. Normal email bodies fit comfortably under
# ~16K characters (a few thousand tokens); the cap exists only to bound
# pathological cases — a streaming bug emitting a giant body before the close
# tag, or a huge quoted reply chain — that would otherwise replay verbatim
# into every subsequent turn of the conversation. Sized to the same order of
# magnitude as ``_MAX_ACTION_SUMMARY_BYTES`` in ``app/endpoints/artifacts.py``
# (which byte-counts a JSON-encoded payload; this one slices a Python str, so
# the unit is characters).
_MAX_BODY_PREVIEW_CHARS = 16 * 1024


class DraftEmailContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: str | list[str]
    subject: str
    body: str
    cc: str | list[str] | None = None
    bcc: str | list[str] | None = None
    attachments: list[MessageAttachmentContent] | None = None
    reply_to_email_id: str | None = None
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None


@artifact(
    artifact_type="draft_email",
    label="Email",
    icon="email",
    actions={"sent": StateAction(timestamp_key="sent_at")},
    content_schema=DraftEmailContent,
    requires_review=True,
    review_resolves_on=["sent"],
    in_progress_status="Composing",
    display_mode="panel",
    description="An email draft the user can review, edit, and send. Emit <draft_email> when the user wants to compose, reply to, or send an email; load the spec for the exact recipient, threading, and attachment fields.",
    agent=["MainAgent", "EmailsAgent"],
)
# Keep recipient guidance aligned with skills/email-drafting/SKILL.md, which carries the fuller decision path.
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Email Draft:**
    `<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
    Required for send-ready drafts: to, subject, body. Optional: cc, bcc, attachments, reply_to_email_id, thread_id, in_reply_to, references.
    Recipient rule: use grounded email addresses; they do not need to exist as CRM contacts. A valid address
    from the user, current draft, provided context, or thread is enough. If only a name/account/role is known,
    resolve the address first (for example with `search_records(..., objects=["contacts"])`,
    `get_contact_information`, or thread participants). If ambiguous, ask instead of guessing.
    For replies in an existing thread, include the canonical reply target so the draft lands in the correct thread:
    - `<thread_id>provider thread ID</thread_id>` (from email_threads or get_email)
    - `<reply_to_email_id>Syncly email_id of the email being replied to</reply_to_email_id>`
    Use `<in_reply_to>` / `<references>` only as fallback threading fields when no Syncly reply target is available.
    When attachments are relevant, include attachment filenames from user-uploaded conversation files.
    Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: comma-separated names.
    To attach a self-generated report, magazine, or cached query result, first call `save_as_file(ref="art_xxx", format=...)` — the artifact's system-event hint names its valid formats — to get a `file_id`, then include `{"file_id": <returned>, "name": <returned>}` in the attachments array.
    Or use the short form `{"art_id": "art_xxx", "format": "docx"}` — the system auto-materializes it server-side.
    To revise: add `id="art_xxx"` attribute.
    """
    body = content.get("body") or ""
    subject = content.get("subject") or "Untitled email"
    to_raw = content.get("to")
    to = to_raw or "?"
    # Return the full body so the agent can ground revise-in-place turns
    # against its own prior output. A truncated preview starves the model of
    # the text it needs to revise, pushing it to re-author from scratch under
    # a brand-new artifact id instead of emitting
    # ``<draft_email id="art_xxx">`` to update in place. Cap at
    # ``_MAX_BODY_PREVIEW_CHARS`` to bound pathological streams.
    body_preview = body if isinstance(body, str) else ""
    return {
        "title": subject,
        "subtitle": f"To {to_raw}" if to_raw else None,
        "to": to,
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": subject,
        "body_preview": body_preview[:_MAX_BODY_PREVIEW_CHARS],
    }
