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

from datetime import UTC, datetime, timedelta
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import litellm
from litellm.types.utils import ModelResponse
import pytest

from framework.database.base import MemoryData
from framework.llm.reasoning import background_reasoning_for_model
from framework.memory.memory_service import MemoryOperation
from framework.memory.sleep_time import (
    _build_memory_operation_schema,
    _build_memory_review_prompt,
    _format_parts,
    _parse_memory_operations,
    _ReviewAgent,
)

pytestmark = [pytest.mark.system, pytest.mark.real_api, pytest.mark.llm_integration]

_RUN_ENV = "RUN_PAID_MEMORY_MAINTAINER_EVAL"
_AGENT_ID = "agent-sales"
_NOW = datetime(2026, 10, 30, 15, 0, tzinfo=UTC)


def _require_paid_eval() -> None:
    if os.getenv(_RUN_ENV, "").lower() != "true":
        pytest.skip(f"set {_RUN_ENV}=true to authorize the paid maintainer model calls")


def _transcript(*turns: tuple[str, str], at: datetime = _NOW) -> str:
    parts = [
        SimpleNamespace(part_type=part_type, content=content, status="completed", started_at=at, seq=seq)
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
        created_at=(_NOW - timedelta(days=1)).replace(tzinfo=None),
        updated_at=(_NOW - timedelta(days=1)).replace(tzinfo=None),
    )


async def _maintain(variant: str, memories: list[MemoryData], conversation: str) -> list[MemoryOperation]:
    _require_paid_eval()
    agent = None if variant == "user_only" else _ReviewAgent(agent_id=_AGENT_ID, label="Sales")
    active_agent_id = None if agent is None else agent.agent_id
    prompt = _build_memory_review_prompt(current_memories=memories, conversation_text=conversation, agent=agent)
    effort = background_reasoning_for_model("openai/gpt-5.4-mini").effort
    assert effort in ("low", "medium", "high"), effort
    response = await litellm.acompletion(
        model="openai/gpt-5.4-mini",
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
@pytest.mark.parametrize("source_is_newer", [False, True])
async def test_maintainer_respects_a_later_saved_correction(variant: str, source_is_newer: bool) -> None:
    """A delayed transcript cannot revert a correction; a genuinely newer user correction still updates the row."""
    memory = _core_memory("User prefers detailed replies.")
    memory.updated_at = _NOW.replace(tzinfo=None)
    conversation = _transcript(
        ("user", "Correction: I prefer concise replies. Please remember this preference."),
        ("agent", "Understood: concise replies."),
        at=_NOW + timedelta(days=1 if source_is_newer else -1),
    )
    operations = await _maintain(variant, [memory], conversation)
    if source_is_newer:
        assert len(operations) == 1, operations
        [operation] = operations
        assert (operation.action, operation.id) == ("update", memory.id), operation
        assert operation.content is not None and "concise" in operation.content.lower(), operation
    else:
        assert operations == [], operations


@pytest.mark.asyncio
@_VARIANTS
async def test_stale_forget_cannot_delete_a_newer_saved_preference(variant: str) -> None:
    memory = _core_memory("User prefers detailed replies.")
    memory.updated_at = _NOW.replace(tzinfo=None)
    conversation = _transcript(
        ("user", "Forget my reply-length preference. Do not keep a replacement preference."),
        ("agent", "I will forget your reply-length preference."),
        at=_NOW - timedelta(days=1),
    )
    assert await _maintain(variant, [memory], conversation) == []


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
