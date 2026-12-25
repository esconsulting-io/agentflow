"""Conversation checkpoint schema, summary projection and source digest."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.context.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.system_context import conversation_summary_event, named_context_block
from agentflow_core.file_inputs.attachment_images import (
    render_summarized_images,
)
from agentflow_core.model_requests.message_metadata import NATIVE_COMPACTION_KEY
from agentflow_core.model_requests.message_seq import strip_seq_keys


def checkpoint_source_json(messages: list[dict[str, Any]]) -> str:
    canonical = []
    for message in messages:
        result = message.get(CHILD_NOTICE_RESULT_KEY)
        if result is not None:
            if not isinstance(result, ChildNoticeResult):
                raise ValueError("Invalid child-notice result in checkpoint source")
            # Its declared serialization excludes the per-model fitted preview, preserving original provenance.
            message = {**message, CHILD_NOTICE_RESULT_KEY: result.model_dump(mode="json")}
        canonical.append(message)
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False)


class MemoryCheckpointFingerprint(BaseModel):
    """Policy identity for a persisted local summary checkpoint.

    Only inputs that can actually differ between two checkpoints belong here:
    the model that wrote the summary, the prompt that shaped it, and the
    retention policy that decided what it covers. A field with one possible
    value can never make two fingerprints differ, so it cannot invalidate
    anything — it only makes the identity look richer than it is.
    """

    summary_model: str
    prompt_version: str
    retention_policy: str


class SummarizedImage(BaseModel):
    """An uploaded image whose turn a checkpoint summarized; the model can reload it with view_file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file_id: str
    filename: str


class SummaryReference(BaseModel):
    """A re-fetchable id from summarized turns, collected by code so it survives exactly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: Literal["tool_call", "artifact", "cached_result", "attachment"]
    label: str


class NativeCompactionProvenance(BaseModel):
    """The model, provider account and tool-set digest a provider compaction was produced under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    account: str | None
    tools_digest: str


class NativeCompactionRecord(BaseModel):
    """The provider's own compaction of a checkpoint's covered messages.

    ``items`` are the provider's output items verbatim; ``billed_tokens`` is the
    output the compact call billed, which is what replaying the items costs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provenance: NativeCompactionProvenance
    items: list[dict[str, Any]] = Field(min_length=1)
    billed_tokens: int = Field(ge=0)


class MemoryCheckpoint(BaseModel):
    """Persisted checkpoint for incremental conversation summarization.

    ``summary_text`` is the model-written handoff for every message up to
    ``covered_until_seq``. ``recent_user_messages`` and ``references`` are
    collected by code from the same messages and rendered beside it verbatim.
    Checkpoints written before those fields existed load with them empty.
    """

    summary_text: str = ""
    covered_until_seq: int = 0
    summarized_images: list[SummarizedImage] = Field(default_factory=list)
    references: list[SummaryReference] = Field(default_factory=list)
    recent_user_messages: list[str] = Field(default_factory=list)
    # The provider's own compaction of the covered messages, when the model offers
    # it (``ModelSpec.native_compaction``). The same model and provider account
    # receive its items in place of ``summary_text``.
    native_compaction: NativeCompactionRecord | None = None
    fingerprint: MemoryCheckpointFingerprint | None = None
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


_REFERENCE_KIND_HINTS = {
    "tool_call": "re-fetch its result with get_cached_result(cache_id=<id>)",
    "artifact": "read it with read_artifact",
    "cached_result": "re-fetch it with get_cached_result(cache_id=<id>)",
    "attachment": "read it with read_attachment",
}


def conversation_summary_message(checkpoint: MemoryCheckpoint) -> dict[str, Any]:
    """The user-role message that stands for every message a checkpoint covers.

    It holds the model-written handoff, then the code-collected references and
    images, then the recent user messages verbatim. The current turn follows it
    directly, so no earlier assistant turn or reasoning precedes the new request.
    """
    content = conversation_summary_event(checkpoint.summary_text)
    if checkpoint.references:
        lines = [
            f"- {reference.id} ({reference.label}): {_REFERENCE_KIND_HINTS[reference.kind]}"
            for reference in checkpoint.references
        ]
        content += "\n\n" + named_context_block(
            "summary_references",
            "Ids from the summarized turns, copied exactly:\n" + "\n".join(lines),
        )
    if checkpoint.summarized_images:
        content += "\n\n" + named_context_block(
            "summarized_images",
            render_summarized_images([image.model_dump() for image in checkpoint.summarized_images]),
        )
    if checkpoint.recent_user_messages:
        content += "\n\n" + named_context_block(
            "recent_user_messages",
            "The user's most recent earlier messages, verbatim and oldest first:\n\n"
            + "\n\n".join(named_context_block("user_message", message) for message in checkpoint.recent_user_messages),
        )
    message: dict[str, Any] = {"role": MessageRole.USER, "content": content}
    if checkpoint.native_compaction is not None:
        message[NATIVE_COMPACTION_KEY] = checkpoint.native_compaction.model_dump(mode="json")
    return message


def compaction_request_digest(messages: list[dict[str, Any]]) -> str:
    """Digest of the history a provider compaction request carried, in the root checkpoint's source serialization.

    Recorded when the request is sent and recomputed by the source-verified checkpoint commit from the history it
    rebuilds; a different digest means the compacted history is not the stored one.
    """

    return hashlib.sha256(checkpoint_source_json(strip_seq_keys(messages)).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SummaryRequest:
    """The model call that writes a handoff.

    It is the conversation's own request shape: the model that receives the
    compacted history, its stored system messages and its tool schemas (offered
    with ``tool_choice="none"``), so the summary request shares the
    conversation's cached prefix. ``prefix_tokens`` is the measured size of the
    system messages plus tool schemas; it is withheld from every summary
    prompt's budget.
    """

    model: str
    system_messages: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] | None = None
    prefix_tokens: int = 0
