"""Model Council ballots: cast one member's vote, validate it and tally the council's votes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from agentflow_core.cancellation import OperationCancelled
from agentflow_core.config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from agentflow_core.first_party.model_council.prompts import build_vote_prompt, build_vote_response_format
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


def validate_vote_payload(payload: Any, ballot_type: str, options: list[str]) -> str | list[str]:
    """The ballot in ``payload``: one exact option, or for ``multi_choice`` a non-empty list of distinct options."""
    if not isinstance(payload, dict):
        raise ValueError("vote response must be a JSON object")
    vote = payload.get("vote")
    if ballot_type == "multi_choice":
        if not isinstance(vote, list) or not vote:
            raise ValueError("multi_choice vote must be a non-empty array")
        clean: list[str] = []
        for item in vote:
            if not isinstance(item, str) or item not in options:
                raise ValueError("vote contains an option outside the ballot")
            if item in clean:
                raise ValueError("vote contains duplicate options")
            clean.append(item)
        return clean

    if not isinstance(vote, str) or vote not in options:
        raise ValueError("vote must be one exact ballot option")
    return vote


async def cast_vote(
    llm_service: Any,
    *,
    member: dict[str, str],
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
) -> dict[str, Any]:
    """The member's ballot, cast on its seated model with that model's background reasoning.

    A provider error or an answer outside the ballot is the member's abstention, carrying the
    error; no other model is tried. Cancellation re-raises.
    """
    model = member["model"]
    prompt = build_vote_prompt(
        question=question, ballot_type=ballot_type, options=options, cast=cast, transcript=transcript, member=member
    )
    try:
        response = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=model,
            stream=False,
            reasoning=background_reasoning_for_model(model),
            response_format=build_vote_response_format(ballot_type, options),
            max_tokens=300,
            tenant_id=tenant_id,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
        vote = validate_vote_payload(json.loads(response.choices[0].message.content or ""), ballot_type, options)
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — a provider or ballot-shape error is this member's abstention
        logger.warning("Council member ballot failed", event="model_council.ballot_failed", exc_info=True)
        return {
            "speaker": member["name"],
            "model": model,
            "vote": None,
            "status": "abstained",
            "error": redact_text(str(e), max_chars=240),
        }
    return {"speaker": member["name"], "model": model, "vote": vote, "status": "cast"}


def tally_votes(options: list[str], votes: list[dict[str, Any]]) -> dict[str, Any]:
    """Count the cast ballots per option; a ``multi_choice`` ballot counts once for each option it selects.

    ``winners`` are the options sharing the highest non-zero count, in ballot order.
    """
    counts = dict.fromkeys(options, 0)
    cast_ballots = 0
    for record in votes:
        if record["status"] != "cast":
            continue
        cast_ballots += 1
        vote = record["vote"]
        for option in vote if isinstance(vote, list) else [vote]:
            counts[option] += 1

    top_count = max(counts.values())
    winners = [option for option, count in counts.items() if count == top_count and count > 0]
    return {
        "total_ballots": len(votes),
        "cast_ballots": cast_ballots,
        "abstentions": len(votes) - cast_ballots,
        "options": [{"option": option, "votes": count} for option, count in counts.items()],
        "winners": winners,
        "tie": len(winners) > 1,
    }


def format_vote_answer(tally: dict[str, Any]) -> str:
    winners = tally["winners"]
    counts_text = ", ".join(f"{item['option']}: {item['votes']}" for item in tally["options"])
    outcome = winners[0] if len(winners) == 1 else f"tie between {', '.join(winners)}"
    return f"Model Council vote result: {outcome}. Tally: {counts_text}"
