"""Shared transcript summarization with writeback to the Core API."""

from __future__ import annotations

from typing import Any

from config.settings import (
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE,
    DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS,
)
from framework.context.tool_context import get_tenant_id
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

TRANSCRIPT_INPUT_CAP = 250_000

GET_MEETING_WITH_TRANSCRIPT_QUERY = """
query MeetingWithTranscript($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcriptSummary
    transcriptActionItems
    transcriptRisks
    transcripts {
      meetingId createdAt participantNames raw
    }
  }
}
"""

SAVE_TRANSCRIPT_SUMMARY_MUTATION = """
mutation SaveTranscriptSummary($input: SaveTranscriptSummaryInput!) {
  saveTranscriptSummary(input: $input) {
    success
    meetingUuid
  }
}
"""

SYSTEM_PROMPT = (
    "You are a meeting transcript analyst. Produce a structured JSON summary of the transcript. "
    "Be specific about names, commitments, and dates mentioned. Only include items explicitly stated "
    "in the transcript — never infer or fabricate."
)

USER_PROMPT_TEMPLATE = """{content}

Return valid JSON with these keys:
- "summary": 3-5 sentence overview of key topics, decisions, and outcomes.
- "action_items": array of {{"owner": "name", "description": "task",
  "due": "date or null"}}. Only items explicitly assigned.
- "risks": array of {{"description": "concern or blocker",
  "severity": "high|medium|low"}}. Concerns, blockers, or
  unresolved issues raised."""


def _extract_transcript_text(transcripts: list[dict[str, Any]]) -> str | None:
    """Extract raw transcript text from the transcript objects returned by the meeting query.

    Recall transcript format: each entry has participant.name and words[].text.
    """
    for t in transcripts:
        raw = t.get("raw")
        if isinstance(raw, str) and raw.strip():
            return raw
        if isinstance(raw, list):
            lines: list[str] = []
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                participant = entry.get("participant") or {}
                speaker = participant.get("name") if isinstance(participant, dict) else None
                speaker = speaker or "Unknown"
                words = entry.get("words")
                if isinstance(words, list):
                    text = " ".join(w.get("text", "") for w in words if isinstance(w, dict)).strip()
                else:
                    text = str(entry.get("text", "")).strip()
                if text:
                    lines.append(f"{speaker}: {text}")
            joined = "\n".join(lines)
            if joined.strip():
                return joined
    return None


async def summarize_transcript(meeting_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """
    Summarize a meeting transcript. Returns persisted summary if already
    summarized (and force=False); otherwise generates via LLM and writes back.
    """
    data = await execute_graphql(
        "MeetingWithTranscript",
        GET_MEETING_WITH_TRANSCRIPT_QUERY,
        {"uuid": meeting_id},
        tool_name="get_transcript_summary",
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not meeting:
        return None

    if not force:
        existing_summary = meeting.get("transcriptSummary")
        if existing_summary:
            return {
                "meeting_id": meeting_id,
                "summary": existing_summary,
                "action_items": meeting.get("transcriptActionItems") or [],
                "risks": meeting.get("transcriptRisks") or [],
                "has_transcript": True,
            }

    transcripts = meeting.get("transcripts") or []
    transcript_text = _extract_transcript_text(transcripts)
    if not transcript_text or not transcript_text.strip():
        return None
    transcript_char_count = len(transcript_text)
    truncated_transcript_text = transcript_text[:TRANSCRIPT_INPUT_CAP]
    if transcript_char_count > TRANSCRIPT_INPUT_CAP:
        logger.info(
            (
                "Transcript input truncated before summarization for meeting %s "
                "(original_chars=%d, cap=%d, dropped_chars=%d)"
            ),
            meeting_id,
            transcript_char_count,
            TRANSCRIPT_INPUT_CAP,
            transcript_char_count - TRANSCRIPT_INPUT_CAP,
        )

    results = await execute_operation(
        OperationConfig(
            operation="summarize_transcript",
            system_prompt=SYSTEM_PROMPT,
            user_prompt_template=USER_PROMPT_TEMPLATE,
            template_name=None,
            response_format={"type": "json_object"},
            model=DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
            temperature=DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE,
            max_tokens=DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS,
            items=[OperationItem(id=meeting_id, payload={"content": truncated_transcript_text})],
        ),
        tenant_id=get_tenant_id(),
    )

    if not results:
        logger.warning("Transcript summarization returned empty results for meeting %s", meeting_id)
        return None

    parsed = results[0].get("result") if isinstance(results[0], dict) else results[0]
    if not isinstance(parsed, dict):
        import json as _json

        try:
            parsed = _json.loads(str(parsed))
        except (ValueError, TypeError):
            logger.warning("Failed to parse transcript summary JSON for meeting %s", meeting_id)
            return None

    summary = parsed.get("summary", "")
    action_items = parsed.get("action_items", [])
    risks = parsed.get("risks", [])

    try:
        await execute_graphql(
            "SaveTranscriptSummary",
            SAVE_TRANSCRIPT_SUMMARY_MUTATION,
            {
                "input": {
                    "meetingUuid": meeting_id,
                    "summary": summary,
                    "actionItems": action_items,
                    "risks": risks,
                    "model": DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
                }
            },
            tool_name="get_transcript_summary",
        )
    except (RuntimeError, ValueError, KeyError):
        logger.warning(
            "Failed to write transcript summary back to API for meeting %s",
            meeting_id,
            exc_info=True,
        )

    return {
        "meeting_id": meeting_id,
        "summary": summary,
        "action_items": action_items,
        "risks": risks,
        "has_transcript": True,
    }
