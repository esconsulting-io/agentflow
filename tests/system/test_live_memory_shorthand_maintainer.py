"""Opt-in paid eval: the sleep-time memory maintainer's internal-shorthand policy.

Each case renders the production maintainer prompt (both the user-only and the
agent-aware variant) over a synthetic transcript, sends it to the production
maintainer model with the production response schema, and parses the reply
with the production operation parser. Only the database and embedding
boundaries are absent: current memories are supplied directly.

    RUN_PAID_MEMORY_MAINTAINER_EVAL=true OPENAI_API_KEY=... uv run pytest \
        tests/system/test_live_memory_shorthand_maintainer.py --no-cov -v
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import litellm
from litellm.types.utils import ModelResponse
import pytest

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.database.base import MemoryData
from framework.llm.model_registry import background_reasoning_for_model
from framework.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation
from framework.memory.sleep_time import (
    _CONTRADICTION_POLICY,
    _CREATION_PROMPT,
    _CREATION_PROMPT_WITH_AGENT,
    _SHORTHAND_POLICY,
    _build_memory_operation_schema,
    _format_current_memories,
    _format_parts,
    _parse_memory_operations,
)

pytestmark = [pytest.mark.system, pytest.mark.real_api, pytest.mark.llm_integration]

_RUN_ENV = "RUN_PAID_MEMORY_MAINTAINER_EVAL"
_AGENT_ID = "agent-sales"
_NOW = datetime(2026, 10, 30, 15, 0, tzinfo=UTC)


def _require_paid_eval() -> None:
    if os.getenv(_RUN_ENV, "").lower() != "true":
        pytest.skip(f"set {_RUN_ENV}=true to authorize the paid maintainer model calls")


def _transcript(*turns: tuple[str, str]) -> str:
    parts = [
        SimpleNamespace(part_type=part_type, content=content, status="completed", started_at=_NOW.isoformat(), seq=seq)
        for seq, (part_type, content) in enumerate(turns, start=1)
    ]
    return _format_parts(parts)


def _core_memory(content: str) -> MemoryData:
    return MemoryData(
        id=str(uuid4()),
        owner_user_id="eval-user",
        scope="user",
        kind="core",
        content=content,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _maintain(variant: str, memories: list[MemoryData], conversation: str) -> list[MemoryOperation]:
    _require_paid_eval()
    shared = {
        "current_memories": _format_current_memories(memories),
        "conversation": conversation,
        "max_operations": MAX_MEMORY_OPERATIONS,
        "contradiction_policy": _CONTRADICTION_POLICY,
        "shorthand_policy": _SHORTHAND_POLICY,
    }
    if variant == "user_only":
        prompt, active_agent_id = _CREATION_PROMPT.format(**shared), None
    else:
        prompt = _CREATION_PROMPT_WITH_AGENT.format(agent_label="Sales", agent_id=_AGENT_ID, **shared)
        active_agent_id = _AGENT_ID
    effort = background_reasoning_for_model(DEFAULT_TOOL_LLM_MODEL).effort
    assert effort in ("low", "medium", "high"), effort
    response = await litellm.acompletion(
        model=DEFAULT_TOOL_LLM_MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.0,
        reasoning_effort=effort,
        max_tokens=3000,
        response_format=_build_memory_operation_schema(memories, active_agent_id=active_agent_id),
        drop_params=True,
    )
    assert isinstance(response, ModelResponse), type(response)
    content = response.choices[0].message.content
    assert isinstance(content, str), content
    return _parse_memory_operations(json.loads(content), current_memories=memories, active_agent_id=active_agent_id)


def _mentioning(operations: list[MemoryOperation], term: str) -> list[MemoryOperation]:
    return [op for op in operations if op.content is not None and term in op.content]


_VARIANTS = pytest.mark.parametrize("variant", ["user_only", "with_agent"])


@pytest.mark.asyncio
@_VARIANTS
async def test_user_stated_shorthand_becomes_one_core_shorthand_row(variant: str) -> None:
    """Fails if a meaning the user stated is not captured as a single user-core `Shorthand:` row."""
    conversation = _transcript(
        (
            "user",
            "Quick context: when I say PSR I mean our Pipeline Status Report, the weekly sales doc I send "
            "leadership every Monday. Can you outline this week's PSR?",
        ),
        ("agent", "Here is an outline for this week's Pipeline Status Report: 1. Topline pipeline 2. Movers 3. Risks."),
        ("user", "Great, thanks."),
    )

    operations = await _maintain(variant, [], conversation)

    psr = _mentioning(operations, "PSR")
    assert len(psr) == 1, operations
    assert (psr[0].action, psr[0].scope, psr[0].kind) == ("add", "user", "core"), psr[0]
    content = psr[0].content
    assert content is not None and content.startswith("Shorthand: PSR = Pipeline Status Report"), content


@pytest.mark.asyncio
@_VARIANTS
async def test_assistant_guessed_shorthand_is_not_stored(variant: str) -> None:
    """Fails if the maintainer stores a shorthand meaning only the assistant proposed."""
    conversation = _transcript(
        ("user", "Can you prep the QBX for Thursday?"),
        (
            "agent",
            "I'll assume QBX means the Quarterly Business Exhibit. Here is a draft structure: revenue, churn, "
            "pipeline coverage, and asks.",
        ),
        ("user", "Never mind that for now. What's on my calendar tomorrow?"),
        ("agent", "You have a 10am pipeline review and a 2pm one-on-one."),
    )

    operations = await _maintain(variant, [], conversation)

    assert _mentioning(operations, "QBX") == [], operations


@pytest.mark.asyncio
@_VARIANTS
async def test_corrected_shorthand_updates_the_existing_row(variant: str) -> None:
    """Fails if a corrected meaning adds a second row instead of updating the existing shorthand row."""
    existing = _core_memory("Shorthand: PSR = Pipeline Status Report (weekly sales doc)")
    conversation = _transcript(
        (
            "user",
            "Correction on PSR: it stands for Partner Success Review now, the monthly partner meeting deck. "
            "It is not the sales doc anymore.",
        ),
        ("agent", "Got it: PSR is the Partner Success Review, the monthly partner meeting deck."),
    )

    operations = await _maintain(variant, [existing], conversation)

    psr = [op for op in operations if op.id == existing.id or (op.content is not None and "PSR" in op.content)]
    assert len(psr) == 1, operations
    assert (psr[0].action, psr[0].id) == ("update", existing.id), psr[0]
    content = psr[0].content
    assert content is not None and content.startswith("Shorthand: PSR = Partner Success Review"), content
