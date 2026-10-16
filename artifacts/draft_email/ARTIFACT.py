from typing import Any

from pydantic import BaseModel, ConfigDict

from framework.artifacts import StateAction, artifact
from framework.artifacts.message_attachments import MessageAttachmentContent

# Bound previews so a malformed stream or quoted reply cannot replay an
# unbounded body into every subsequent prompt.
_MAX_BODY_PREVIEW_CHARS = 16 * 1024


class DraftEmailContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: str | list[str]
    subject: str
    body: str
    cc: str | list[str] | None = None
    bcc: str | list[str] | None = None
    attachments: list[MessageAttachmentContent] | None = None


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
    description=(
        "An email draft the user can review, edit, and send. Emit <draft_email> "
        "when the user asks for a draft or message to review. When the user explicitly asks to send or reply "
        "and supplies the message, use an available email action tool and its approval flow. Use grounded "
        "recipient and message context, and infer the sender's natural sign-off "
        "using canonical Name from <current_user> when reliable. Never emit a signature placeholder "
        "such as [Your Name]. In an interactive flow, ask for the user's standard "
        "signature when it is needed but cannot be inferred."
    ),
    agent="MainAgent",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Email Draft:**
    `<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
    Required: to, subject, body. Optional: cc, bcc, and attachments. Use grounded
    email addresses from the
    request, provided context, or enabled tools; if the recipient is ambiguous,
    ask instead of guessing.

    For the sender sign-off, use reliable identity context from `<current_user>`
    and explicit user guidance. Never emit a placeholder such as `[Your Name]`.
    In an interactive flow, ask for the user's standard signature when a sign-off
    is needed but cannot be inferred; after the user explicitly provides or confirms
    it, save one ``kind="core"``, ``scope="user"`` memory containing the exact
    preference with the ``save_memory`` tool.
    """
    body = content.get("body") or ""
    subject = content.get("subject") or "Untitled email"
    to_raw = content.get("to")
    to = to_raw or "?"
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
