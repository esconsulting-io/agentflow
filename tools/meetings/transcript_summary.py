"""Shared transcript summarization with writeback to the Core API."""

from __future__ import annotations

import asyncio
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

GET_TRANSCRIPT_WITH_TEXT_QUERY = """
query GetTranscriptWithText($input: GetTranscriptInput!) {
  getTranscript(input: $input) {
    transcript {
      meetingId botId createdAt participantNames text
    }
  }
}
"""

GET_TRANSCRIPTS_QUERY = """
query GetTranscripts($input: GetTranscriptsInput!) {
  getTranscripts(input: $input) {
    transcripts {
      meetingId botId title createdAt durationSeconds participantNames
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
- "action_items": array of {{"owner": "name", "description": "task", "due": "date or null"}}. Only items explicitly assigned.
- "risks": array of {{"description": "concern or blocker", "severity": "high|medium|low"}}. Concerns, blockers, or unresolved issues raised."""


GET_MEETING_SUMMARY_QUERY = """
query MeetingSummaryCheck($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcriptSummary
    transcriptActionItems
    transcriptRisks
  }
}
"""


async def _fetch_existing_summary(meeting_id: str) -> dict[str, Any] | None:
    """Check if the meeting already has a persisted transcript summary."""
    try:
        data = await execute_graphql(
            "MeetingSummaryCheck",
            GET_MEETING_SUMMARY_QUERY,
            {"uuid": meeting_id},
            tool_name="get_transcript_summary",
        )
        meeting = data.get("meeting") if isinstance(data, dict) else None
        if not isinstance(meeting, dict):
            return None
        summary = meeting.get("transcriptSummary")
        if not summary:
            return None
        return {
            "meeting_id": meeting_id,
            "summary": summary,
            "action_items": meeting.get("transcriptActionItems") or [],
            "risks": meeting.get("transcriptRisks") or [],
            "has_transcript": True,
        }
    except Exception:
        logger.warning("Failed to check existing summary for meeting %s", meeting_id, exc_info=True)
        return None


async def _fetch_transcript_text(meeting_id: str) -> str | None:
    """Fetch transcript text for a meeting. Returns None if no transcript exists."""
    data = await execute_graphql(
        "GetTranscripts",
        GET_TRANSCRIPTS_QUERY,
        {"input": {"meetingId": meeting_id}},
        tool_name="get_transcript_summary",
    )
    transcripts = (data.get("getTranscripts") or {}).get("transcripts", [])
    if not transcripts:
        return None

    bot_id = transcripts[0].get("botId")
    if not bot_id:
        return None

    text_data = await execute_graphql(
        "GetTranscriptWithText",
        GET_TRANSCRIPT_WITH_TEXT_QUERY,
        {"input": {"botId": bot_id}},
        tool_name="get_transcript_summary",
    )
    return (text_data.get("getTranscript") or {}).get("transcript", {}).get("text")


async def summarize_transcript(meeting_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """
    Summarize a meeting transcript. Returns persisted summary from API if already
    summarized; otherwise generates via LLM and writes back.

    Args:
        meeting_id: UUID of the meeting.
        force: If True, regenerate even if a summary already exists.

    Returns dict with keys: summary, action_items, risks, has_transcript.
    Returns None if no transcript exists.
    """
    if force:
        transcript_text = await _fetch_transcript_text(meeting_id)
    else:
        existing_task = asyncio.ensure_future(_fetch_existing_summary(meeting_id))
        transcript_task = asyncio.ensure_future(_fetch_transcript_text(meeting_id))
        existing = await existing_task
        if existing:
            transcript_task.cancel()
            try:
                await transcript_task
            except (asyncio.CancelledError, Exception):
                pass
            return existing
        transcript_text = await transcript_task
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
    except Exception:
        logger.warning("Failed to write transcript summary back to API for meeting %s", meeting_id, exc_info=True)

    return {
        "meeting_id": meeting_id,
        "summary": summary,
        "action_items": action_items,
        "risks": risks,
        "has_transcript": True,
    }
