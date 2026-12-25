from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from agentflow_core.artifacts import StateAction, artifact
from agentflow_core.artifacts.message_attachments import MessageAttachmentContent

# Bound previews so a malformed stream or quoted reply cannot replay an
# unbounded body into every subsequent prompt.
_MAX_BODY_PREVIEW_CHARS = 16 * 1024

EmailId = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
        description="email_id (UUID) of the email this draft replies to.",
    ),
]


class DraftEmailContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: str | list[str] = ""
    subject: str
    body: str
    cc: str | list[str] | None = None
    bcc: str | list[str] | None = None
    attachments: list[MessageAttachmentContent] | None = None
    reply_to_email_id: EmailId | None = None
    reply_all: StrictBool = False

    @model_validator(mode="after")
    def _reply_all_requires_target(self) -> "DraftEmailContent":
        if self.reply_all and self.reply_to_email_id is None:
            raise ValueError("reply_all requires reply_to_email_id")
        return self


@artifact(
    name="draft_email",
    label="Email",
    icon="email",
    actions={"sent": StateAction(timestamp_key="sent_at")},
    content_schema=DraftEmailContent,
    accepts_attachments=True,
    stream_preview_requires=[("subject", "body")],
    requires_review=True,
    review_resolves_on=["sent"],
    in_progress_status="Composing",
    display_mode="panel",
    description=(
        "An email draft the user can review, edit, and send. Emit <draft_email> "
        "when the user wants to compose, reply to, or send an email. Omit unknown addresses. "
        "Ground the message in the supplied facts and infer the sender's natural sign-off "
        "using canonical Name from <current_user> when reliable. Never emit a signature placeholder "
        "such as [Your Name]. In an interactive flow, ask for the user's standard "
        "signature when it is needed but cannot be inferred. For a reply, set reply_to_email_id "
        "so the draft stays in its thread."
    ),
    agent="MainAgent",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Email Draft:**
    `<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
    Required: subject, body. Optional: to, cc, bcc, attachments, reply_to_email_id, reply_all.
    Only include addresses supplied by the user, context or tools. Leave unresolved
    recipients out of the draft. Preserve the facts and commitments provided.

    For a reply, set `<reply_to_email_id>` to the `email_id` being answered
    so saving or sending keeps the thread; add `<reply_all>true</reply_all>` for
    reply-all and still list every recipient in to/cc.

    For the sender sign-off, use reliable identity context from `<current_user>`
    and explicit user guidance. Never emit a placeholder such as `[Your Name]`.
    In an interactive flow, ask for the user's standard signature when a sign-off
    is needed but cannot be inferred. After the user explicitly provides or confirms
    it, save one ``kind="core"``, ``scope="user"`` memory containing the exact
    preference only when ``save_memory`` is available and memory settings permit it.
    Otherwise use the signature for this draft without claiming it has been saved.
    """
    body = content.get("body") or ""
    subject = content.get("subject") or "Untitled email"
    to_raw = content.get("to")
    to = to_raw or "?"
    body_preview = body if isinstance(body, str) else ""
    summary = {
        "title": subject,
        "subtitle": f"To {to_raw}" if to_raw else None,
        "to": to,
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": subject,
        "preview": body_preview[:_MAX_BODY_PREVIEW_CHARS],
    }
    reply_to_email_id = content.get("reply_to_email_id")
    if reply_to_email_id:
        summary["reply_to_email_id"] = reply_to_email_id
        summary["reply_all"] = content.get("reply_all") is True
    return summary
