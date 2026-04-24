"""Shared transcript summarization with writeback to the Core API."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from config.settings import (
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
    DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE,
    DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS,
)
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.response_formats import strict_json_schema
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql
from tools.users.user_tools import fetch_users, match_users_by_name

# Strict JSON schema for transcript summarization. Replaces the json_object
# mode that required a defensive `_json.loads(str(parsed))` double-parse
# fallback when the upstream operation stringified the payload.
_TRANSCRIPT_SUMMARY_SCHEMA = strict_json_schema(
    "transcript_summary",
    properties={
        "summary": {"type": "string"},
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "owner": {"type": "string"},
                    "description": {"type": "string"},
                    "due": {"type": ["string", "null"]},
                    "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                    "linked_account_id": {"type": ["string", "null"]},
                    "linked_account_name": {"type": ["string", "null"]},
                },
                "required": [
                    "title",
                    "owner",
                    "description",
                    "due",
                    "priority",
                    "linked_account_id",
                    "linked_account_name",
                ],
                "additionalProperties": False,
            },
        },
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": ["description", "severity"],
                "additionalProperties": False,
            },
        },
    },
    required=["summary", "action_items", "risks"],
)

logger = get_logger()

TRANSCRIPT_INPUT_CAP = 250_000
LINKED_ACCOUNTS_CONTEXT_CAP = 12_000
ALLOWED_RISK_SEVERITIES = {"low", "medium", "high", "critical"}
ALLOWED_TASK_PRIORITIES = {"high", "medium", "low"}

GET_MEETING_WITH_TRANSCRIPT_QUERY = """
query MeetingWithTranscript($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcriptSummary
    transcriptActionItems
    transcriptRisks
    transcripts {
      meetingId
      createdAt
      participantNames
      raw
      text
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
- "action_items": array of {{"title": "short task name", "owner": "name",
  "description": "task details", "due": "YYYY-MM-DD or null",
  "priority": "high|medium|low", "linked_account_id": "string|null",
  "linked_account_name": "string|null"}}.
  "title" must be concise (3-8 words) and distinct from "description".
  Only items explicitly assigned.
  When linked account context is provided, populate linked_account_id (and optionally
  linked_account_name) only when the transcript clearly ties the action item to that
  account or one of its contacts. Leave these fields null when uncertain.
  Never assign every action item to an account by default.
- "risks": array of {{"description": "concern or blocker",
  "severity": "high|medium|low"}}. Concerns, blockers, or
  unresolved issues raised."""


class TranscriptSummaryValidationError(RuntimeError):
    """Raised when LLM transcript summary payload cannot be validated."""


class TranscriptSummaryExecutionError(RuntimeError):
    """Raised when upstream LLM execution fails before payload validation."""


class TranscriptNotFoundError(RuntimeError):
    """Meeting UUID does not exist."""


class NoTranscriptError(RuntimeError):
    """Meeting exists but has no transcript records (no bot scheduled)."""


class TranscriptPendingError(RuntimeError):
    """Transcript records exist but text is not yet available (Recall still processing)."""


def _coerce_non_empty_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _build_due_date_context(now_utc: datetime | None = None) -> str:
    reference_now = now_utc or datetime.now(timezone.utc)
    reference_date = reference_now.date().isoformat()
    reference_weekday = reference_now.strftime("%A")
    reference_timestamp = reference_now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return (
        "Reference date context (UTC):\n"
        f"- current_datetime: {reference_timestamp}\n"
        f"- current_date: {reference_date} ({reference_weekday})\n"
        "- Resolve relative due terms (today, tomorrow, next Friday, this week) against current_date.\n"
        "- For action_items[].due, always return an absolute YYYY-MM-DD date when resolvable; otherwise return null."
    )


def _normalize_linked_accounts_context(
    linked_accounts_context: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], set[str]]:
    if not isinstance(linked_accounts_context, dict):
        return [], set()

    raw_accounts = linked_accounts_context.get("accounts")
    if not isinstance(raw_accounts, list):
        return [], set()

    normalized_accounts: list[dict[str, Any]] = []
    allowed_account_ids: set[str] = set()
    for account in raw_accounts:
        if not isinstance(account, dict):
            continue

        account_id = _coerce_non_empty_string(account.get("account_id")) or _coerce_non_empty_string(
            account.get("accountId")
        )
        if not account_id:
            continue

        account_name = _coerce_non_empty_string(account.get("account_name")) or _coerce_non_empty_string(
            account.get("accountName")
        )
        contacts: list[dict[str, str | None]] = []
        raw_contacts = account.get("contacts")
        if isinstance(raw_contacts, list):
            for contact in raw_contacts:
                if not isinstance(contact, dict):
                    continue
                contact_id = _coerce_non_empty_string(contact.get("contact_id")) or _coerce_non_empty_string(
                    contact.get("contactId")
                )
                full_name = _coerce_non_empty_string(contact.get("full_name")) or _coerce_non_empty_string(
                    contact.get("fullName")
                )
                email = _coerce_non_empty_string(contact.get("email"))
                title = _coerce_non_empty_string(contact.get("title"))
                if not any([contact_id, full_name, email]):
                    continue
                contacts.append(
                    {
                        "contact_id": contact_id,
                        "full_name": full_name,
                        "email": email,
                        "title": title,
                    }
                )

        normalized_accounts.append(
            {
                "account_id": account_id,
                "account_name": account_name,
                "contacts": contacts,
            }
        )
        allowed_account_ids.add(account_id)

    return normalized_accounts, allowed_account_ids


def _build_linked_accounts_context_block(normalized_accounts: list[dict[str, Any]]) -> str:
    if not normalized_accounts:
        return ""

    import json as _json

    trimmed_accounts: list[dict[str, Any]] = []
    did_truncate = False
    for account in normalized_accounts:
        candidate_account = {
            "account_id": account.get("account_id"),
            "account_name": account.get("account_name"),
            "contacts": [],
        }
        candidate_accounts = [*trimmed_accounts, candidate_account]
        if len(_json.dumps(candidate_accounts, ensure_ascii=True)) > LINKED_ACCOUNTS_CONTEXT_CAP:
            did_truncate = True
            break

        for contact in account.get("contacts", []):
            candidate_account_with_contact = {
                **candidate_account,
                "contacts": [*candidate_account["contacts"], contact],
            }
            candidate_accounts = [*trimmed_accounts, candidate_account_with_contact]
            if len(_json.dumps(candidate_accounts, ensure_ascii=True)) > LINKED_ACCOUNTS_CONTEXT_CAP:
                did_truncate = True
                break
            candidate_account = candidate_account_with_contact

        trimmed_accounts.append(candidate_account)
        if did_truncate:
            break

    accounts_payload = _json.dumps(trimmed_accounts, ensure_ascii=True)
    truncation_note = "\nNote: linked account context is truncated to fit prompt budget." if did_truncate else ""
    return (
        "Linked account context for optional task linking:\n"
        f"{accounts_payload}\n"
        "Use linked_account_id only when transcript evidence clearly points to one "
        f"of these accounts or one of these contacts.{truncation_note}"
    )


def _build_summary_prompt_content(
    transcript_text: str,
    *,
    linked_accounts_context: dict[str, Any] | None = None,
) -> tuple[str, set[str]]:
    date_context = _build_due_date_context()
    normalized_accounts, allowed_account_ids = _normalize_linked_accounts_context(linked_accounts_context)
    accounts_context = _build_linked_accounts_context_block(normalized_accounts)
    parts = [date_context]
    if accounts_context:
        parts.append(accounts_context)
    parts.append(f"Transcript:\n{transcript_text}")
    return "\n\n".join(parts), allowed_account_ids


def _value_preview(value: Any, *, max_len: int = 200) -> str:
    value_type = type(value).__name__
    if value is None:
        return "type=NoneType"
    if isinstance(value, str):
        return f"type=str,len={len(value)}"
    if isinstance(value, bytes):
        return f"type=bytes,len={len(value)}"
    if isinstance(value, dict):
        keys = sorted(str(k) for k in value)
        key_preview = keys[:10]
        if len(keys) > 10:
            key_preview.append("...")
        return f"type=dict,len={len(value)},keys={key_preview}"
    if isinstance(value, list | tuple | set):
        item_types = sorted({type(item).__name__ for item in value})
        item_preview = item_types[:5]
        if len(item_types) > 5:
            item_preview.append("...")
        return f"type={value_type},len={len(value)},item_types={item_preview}"
    preview = repr(value)
    if len(preview) > max_len:
        preview = f"{preview[:max_len]}..."
    return f"type={value_type},repr={preview}"


def _coerce_array_payload(value: Any, *, field_name: str, meeting_id: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        import json as _json

        try:
            decoded = _json.loads(value)
        except (ValueError, TypeError):
            logger.warning(
                f"Transcript summary {field_name} string payload failed JSON decode "
                f"for meeting {meeting_id} (raw_preview={_value_preview(value)})"
            )
            return []
        if not isinstance(decoded, list):
            logger.warning(
                f"Transcript summary {field_name} decoded JSON was not an array "
                f"for meeting {meeting_id} (decoded_type={type(decoded).__name__}, "
                f"decoded_preview={_value_preview(decoded)})"
            )
            return []
        return decoded
    return []


def _normalize_action_items(
    raw_items: Any,
    meeting_id: str,
    *,
    allow_legacy_description_title_fallback: bool = False,
    allowed_linked_account_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    parsed_items = _coerce_array_payload(raw_items, field_name="action_items", meeting_id=meeting_id)
    if raw_items is not None and not isinstance(raw_items, list | str):
        logger.warning(
            f"Transcript summary action_items type mismatch for meeting {meeting_id} "
            f"(expected=list|json-string, actual={type(raw_items).__name__}, "
            f"preview={_value_preview(raw_items)})"
        )

    dropped_count = 0
    dropped_non_object = 0
    dropped_missing_title = 0
    dropped_missing_description = 0
    fallback_title_from_description = 0
    for item in parsed_items:
        if not isinstance(item, dict):
            dropped_count += 1
            dropped_non_object += 1
            continue

        title = _coerce_non_empty_string(item.get("title")) or _coerce_non_empty_string(item.get("name"))
        if not title and allow_legacy_description_title_fallback:
            title = _coerce_non_empty_string(item.get("description"))
            if title:
                fallback_title_from_description += 1
        if not title:
            dropped_count += 1
            dropped_missing_title += 1
            continue

        description = _coerce_non_empty_string(item.get("description"))
        if not description:
            dropped_count += 1
            dropped_missing_description += 1
            continue

        owner = _coerce_non_empty_string(item.get("owner"))
        due = _coerce_non_empty_string(item.get("due"))
        priority = (_coerce_non_empty_string(item.get("priority")) or "medium").lower()
        if priority not in ALLOWED_TASK_PRIORITIES:
            priority = "medium"
        linked_account_id = _coerce_non_empty_string(item.get("linked_account_id")) or _coerce_non_empty_string(
            item.get("linkedAccountId")
        )
        if (
            linked_account_id
            and allowed_linked_account_ids is not None
            and linked_account_id not in allowed_linked_account_ids
        ):
            linked_account_id = None
        linked_account_name = (
            _coerce_non_empty_string(item.get("linked_account_name"))
            or _coerce_non_empty_string(item.get("linkedAccountName"))
            if linked_account_id
            else None
        )

        normalized.append(
            {
                "title": title,
                "owner": owner or "",
                "description": description,
                "due": due,
                "priority": priority,
                "linked_account_id": linked_account_id,
                "linked_account_name": linked_account_name,
            }
        )

    if dropped_count > 0:
        logger.warning(
            f"Transcript summary action_items normalization dropped invalid entries "
            f"for meeting {meeting_id} (received={len(parsed_items)}, "
            f"kept={len(normalized)}, dropped={dropped_count}, "
            f"dropped_non_object={dropped_non_object}, "
            f"dropped_missing_title={dropped_missing_title}, "
            f"dropped_missing_description={dropped_missing_description}, "
            f"fallback_title_from_description={fallback_title_from_description})"
        )
    elif fallback_title_from_description > 0:
        logger.warning(
            f"Transcript summary action_items normalization used legacy "
            f"description->title fallback for meeting {meeting_id} "
            f"(received={len(parsed_items)}, kept={len(normalized)}, "
            f"fallback_title_from_description={fallback_title_from_description})"
        )

    return normalized


def _normalize_risks(raw_risks: Any, meeting_id: str) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    parsed_risks = _coerce_array_payload(raw_risks, field_name="risks", meeting_id=meeting_id)
    if raw_risks is not None and not isinstance(raw_risks, list | str):
        logger.warning(
            f"Transcript summary risks type mismatch for meeting {meeting_id} "
            f"(expected=list|json-string, actual={type(raw_risks).__name__}, "
            f"preview={_value_preview(raw_risks)})"
        )

    dropped_count = 0
    dropped_non_object = 0
    dropped_missing_description = 0
    severity_normalized_to_null = 0
    for risk in parsed_risks:
        if not isinstance(risk, dict):
            dropped_count += 1
            dropped_non_object += 1
            continue

        description = _coerce_non_empty_string(risk.get("description"))
        if not description:
            dropped_count += 1
            dropped_missing_description += 1
            continue

        severity = _coerce_non_empty_string(risk.get("severity"))
        normalized_severity = severity.lower() if severity else None
        if normalized_severity not in ALLOWED_RISK_SEVERITIES:
            if normalized_severity is not None:
                severity_normalized_to_null += 1
            normalized_severity = None

        normalized.append(
            {
                "description": description,
                "severity": normalized_severity,
            }
        )

    if dropped_count > 0:
        logger.warning(
            f"Transcript summary risks normalization dropped invalid entries "
            f"for meeting {meeting_id} (received={len(parsed_risks)}, "
            f"kept={len(normalized)}, dropped={dropped_count}, "
            f"dropped_non_object={dropped_non_object}, "
            f"dropped_missing_description={dropped_missing_description}, "
            f"severity_normalized_to_null={severity_normalized_to_null})"
        )
    elif severity_normalized_to_null > 0:
        logger.warning(
            f"Transcript summary risks normalization coerced unsupported severities "
            f"to null for meeting {meeting_id} (received={len(parsed_risks)}, "
            f"kept={len(normalized)}, "
            f"severity_normalized_to_null={severity_normalized_to_null})"
        )

    return normalized


def _normalize_llm_summary_payload(
    parsed: dict[str, Any],
    meeting_id: str,
    *,
    allowed_linked_account_ids: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    summary = _coerce_non_empty_string(parsed.get("summary"))
    if not summary:
        available_keys = sorted(parsed.keys())
        summary_preview = _value_preview(parsed.get("summary"))
        raise ValueError(
            "LLM transcript summary payload missing non-empty summary "
            f"(available_keys={available_keys}, summary_preview={summary_preview})"
        )

    # Accept both snake_case and camelCase forms for action items.
    raw_action_items = parsed.get("action_items")
    if raw_action_items is None:
        raw_action_items = parsed.get("actionItems")

    raw_risks = parsed.get("risks")

    action_items = _normalize_action_items(
        raw_action_items,
        meeting_id,
        allowed_linked_account_ids=allowed_linked_account_ids,
    )
    risks = _normalize_risks(raw_risks, meeting_id)

    return summary, action_items, risks


def extract_transcript_text(transcripts: list[dict[str, Any]]) -> str | None:
    """Extract raw transcript text from the transcript objects returned by the meeting query.

    Recall transcript format: each entry has participant.name and words[].text.
    The Core API may expose transcript content via either `text` or `raw`.
    """
    for t in transcripts:
        plain_text = t.get("text")
        if isinstance(plain_text, str) and plain_text.strip():
            return plain_text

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


async def _enrich_action_item_owners(
    action_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Enrich action item owners with userId and email from the user directory."""
    owner_names = []
    for item in action_items:
        owner = item.get("owner")
        if isinstance(owner, str) and owner.strip():
            owner_names.append(owner)
    if not owner_names:
        return action_items

    try:
        users = await fetch_users()
    except (ToolError, RuntimeError, ValueError, OSError):
        return action_items

    resolved, _ = match_users_by_name(owner_names, users)
    resolved_map = {r["input"].lower(): r for r in resolved}

    enriched: list[dict[str, Any]] = []
    for item in action_items:
        owner = item.get("owner")
        normalized_owner = owner.lower() if isinstance(owner, str) else ""
        match = resolved_map.get(normalized_owner)
        if match:
            enriched.append({**item, "userId": match["userId"], "email": match["email"]})
        else:
            enriched.append(item)
    return enriched


async def summarize_transcript(
    meeting_id: str,
    *,
    force: bool = False,
    linked_accounts_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Summarize a meeting transcript. Returns persisted summary if already
    summarized (and force=False); otherwise generates via LLM and writes back.

    Raises:
        TranscriptNotFoundError: Meeting UUID does not exist.
        NoTranscriptError: Meeting has no transcript records.
        TranscriptPendingError: Transcript records exist but have no usable text.
        TranscriptSummaryExecutionError: LLM execution failed.
        TranscriptSummaryValidationError: LLM returned invalid payload.
    """
    data = await execute_graphql(
        "MeetingWithTranscript",
        GET_MEETING_WITH_TRANSCRIPT_QUERY,
        {"uuid": meeting_id},
        tool_name="get_transcript_summary",
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not meeting:
        raise TranscriptNotFoundError(f"Meeting not found: {meeting_id}")

    if not force:
        existing_summary = meeting.get("transcriptSummary")
        if existing_summary:
            action_items = _normalize_action_items(
                meeting.get("transcriptActionItems"),
                meeting_id,
                allow_legacy_description_title_fallback=True,
            )
            action_items = await _enrich_action_item_owners(action_items)
            return {
                "meeting_id": meeting_id,
                "summary": existing_summary,
                "action_items": action_items,
                "risks": meeting.get("transcriptRisks") or [],
                "has_transcript": True,
            }

    transcripts = meeting.get("transcripts") or []
    if not transcripts:
        raise NoTranscriptError(f"No transcript records for meeting {meeting_id}")

    transcript_text = extract_transcript_text(transcripts)
    if not transcript_text:
        raise TranscriptPendingError(f"Transcript text not yet available for meeting {meeting_id}")
    transcript_char_count = len(transcript_text)
    truncated_transcript_text = transcript_text[:TRANSCRIPT_INPUT_CAP]
    prompt_content, allowed_linked_account_ids = _build_summary_prompt_content(
        truncated_transcript_text,
        linked_accounts_context=linked_accounts_context,
    )
    if transcript_char_count > TRANSCRIPT_INPUT_CAP:
        logger.info(
            f"Transcript input truncated before summarization for meeting {meeting_id} "
            f"(original_chars={transcript_char_count}, cap={TRANSCRIPT_INPUT_CAP}, "
            f"dropped_chars={transcript_char_count - TRANSCRIPT_INPUT_CAP})"
        )

    results = await execute_operation(
        OperationConfig(
            operation="summarize_transcript",
            system_prompt=SYSTEM_PROMPT,
            user_prompt_template=USER_PROMPT_TEMPLATE,
            template_name=None,
            response_format=_TRANSCRIPT_SUMMARY_SCHEMA,
            model=DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
            temperature=DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE,
            max_tokens=DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS,
            items=[OperationItem(id=meeting_id, payload={"content": prompt_content})],
        ),
        tenant_id=get_tenant_id(),
    )

    if not results:
        raise TranscriptSummaryExecutionError(
            f"Transcript summarization returned empty results for meeting {meeting_id}"
        )

    first_result = results[0]
    if isinstance(first_result, dict):
        execution_failed = first_result.get("success") is False
        upstream_error = first_result.get("error")
        if execution_failed or upstream_error:
            error_text = str(upstream_error or "Unknown LLM execution failure")
            logger.warning(
                f"Transcript summary generation failed before payload normalization "
                f"for meeting {meeting_id} (upstream_error={error_text})"
            )
            raise TranscriptSummaryExecutionError(error_text)

    parsed = first_result.get("result") if isinstance(first_result, dict) else first_result
    if not isinstance(parsed, dict):
        import json as _json

        try:
            parsed = _json.loads(str(parsed))
        except (ValueError, TypeError) as exc:
            raw_type = type(results[0]).__name__
            raw_preview = _value_preview(results[0])
            logger.warning(
                f"Failed to parse transcript summary JSON for meeting {meeting_id} "
                f"(raw_result_type={raw_type}, raw_result_preview={raw_preview})"
            )
            raise TranscriptSummaryValidationError(
                "LLM returned non-JSON transcript summary payload "
                f"(raw_result_type={raw_type}, raw_result_preview={raw_preview})"
            ) from exc
        if not isinstance(parsed, dict):
            decoded_type = type(parsed).__name__
            decoded_preview = _value_preview(parsed)
            logger.warning(
                f"Transcript summary JSON payload was not an object for meeting {meeting_id} "
                f"(decoded_type={decoded_type}, decoded_preview={decoded_preview})"
            )
            raise TranscriptSummaryValidationError(
                "LLM returned JSON transcript summary payload that was not an object "
                f"(decoded_type={decoded_type}, decoded_preview={decoded_preview})"
            )

    try:
        summary, action_items, risks = _normalize_llm_summary_payload(
            parsed,
            meeting_id,
            allowed_linked_account_ids=allowed_linked_account_ids,
        )
    except ValueError as exc:
        logger.warning(f"Transcript summary payload validation failed for meeting {meeting_id}: {exc}")
        raise TranscriptSummaryValidationError(str(exc)) from exc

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
            f"Failed to write transcript summary back to API for meeting {meeting_id}",
            exc_info=True,
        )

    action_items = await _enrich_action_item_owners(action_items)

    return {
        "meeting_id": meeting_id,
        "summary": summary,
        "action_items": action_items,
        "risks": risks,
        "has_transcript": True,
    }
