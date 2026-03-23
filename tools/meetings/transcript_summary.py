"""Shared transcript summarization via LLM.

Note: the Core API schema does not yet have transcriptSummary / transcriptActionItems /
transcriptRisks fields or a SaveTranscriptSummary mutation. Until those are added,
every call generates a fresh summary (no server-side caching).
"""

from __future__ import annotations

from typing import Any

from config.settings import (
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE,
    DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS,
)
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

TRANSCRIPT_INPUT_CAP = 15_000

GET_MEETING_WITH_TRANSCRIPT_QUERY = """
query MeetingWithTranscript($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcripts {
      meetingId createdAt participantNames raw
    }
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
- "action_items": array of {{"owner": "name", "description": "task", "due": "date or null"}}. Only items explicitly assigned.
- "risks": array of {{"description": "concern or blocker", "severity": "high|medium|low"}}. Concerns, blockers, or unresolved issues raised."""


def _extract_transcript_text(transcripts: list[dict[str, Any]]) -> str | None:
    """Extract raw transcript text from the transcript objects returned by the meeting query."""
    for t in transcripts:
        raw = t.get("raw")
        if isinstance(raw, str) and raw.strip():
            return raw
        if isinstance(raw, list):
            text = "\n".join(
                f"{entry.get('speaker', 'Unknown')}: {entry.get('text', '')}"
                for entry in raw if isinstance(entry, dict)
            )
            if text.strip():
                return text
    return None


async def summarize_transcript(meeting_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """Fetch transcript text via GraphQL and generate an LLM summary."""
    data = await execute_graphql(
        "MeetingWithTranscript",
        GET_MEETING_WITH_TRANSCRIPT_QUERY,
        {"uuid": meeting_id},
        tool_name="get_transcript_summary",
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not meeting:
        return None

    transcripts = meeting.get("transcripts") or []
    transcript_text = _extract_transcript_text(transcripts)
    if not transcript_text or not transcript_text.strip():
        return None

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
            items=[OperationItem(id=meeting_id, payload={"content": transcript_text[:TRANSCRIPT_INPUT_CAP]})],
        ),
        tenant_id=None,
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

    return {
        "meeting_id": meeting_id,
        "summary": parsed.get("summary", ""),
        "action_items": parsed.get("action_items", []),
        "risks": parsed.get("risks", []),
        "has_transcript": True,
    }
