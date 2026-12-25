"""Golden-path copy reference for a small stateful artifact.

This folder is underscore-prefixed, so discovery skips it. Copy it to
``artifacts/customer_note/`` and remove the prefix to make it real.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

from agentflow_core.artifacts import StateAction, artifact


class CustomerNoteContent(BaseModel):
    title: str = Field(description="Short note title.")
    body: str = Field(description="The note body shown in the artifact panel.")


class CustomerNoteState(BaseModel):
    status: Literal["draft", "saved"] = "draft"
    saved_note_id: str | None = None


@artifact(
    name="customer_note",
    label="Customer Note",
    description="A tiny reference artifact with typed content, typed state, one action, and a preview.",
    icon="article",
    content_schema=CustomerNoteContent,
    state_schema=CustomerNoteState,
    actions={"saved": StateAction()},
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Customer Note:** `<customer_note>{"title":"...","body":"..."}</customer_note>`
    Required: title, body.
    Use this as a copyable reference for the smallest useful artifact.
    """
    title = str(content.get("title") or "Untitled note")
    body = str(content.get("body") or "")
    return {
        "title": title,
        "subtitle": f"{len(body.split())} word note" if body else "Draft note",
        "preview": body[:200],
    }
