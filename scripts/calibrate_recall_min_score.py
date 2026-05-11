#!/usr/bin/env python3
"""Seed both recall stores and dump ts_rank score distributions.

Drops + rebuilds a calibration-only workspace (one user, one agent, ~15
archival blocks, ~6 conversations × ~5 parts), then runs a fixed query suite
against both archival recall and conversation recall. Output is a pair of
score tables sorted by score so a human can pick the cut between
"obviously relevant" and "obvious noise".

The default ``min_score`` baked into ``MemoryPolicy`` comes from this run.

Run with:

    DATABASE_URL=postgresql+asyncpg://... \\
        uv run python scripts/calibrate_recall_min_score.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import text

from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationData,
    ConversationPartData,
)
from framework.database.connection import get_database
from framework.memory.memory_service import update_memory_block
from framework.services.conversation_service import ConversationService

_CAL_USER_ID = "calibration-user"
_NOISE_USER_ID = f"{_CAL_USER_ID}-noise"
# Agent id is resolved at runtime from the agents table (any active agent
# will do — the calibration is about ts_rank score distributions, not agent
# behaviour).
_CAL_AGENT_ID: str | None = None


# ────────────────────────────────────────────────────────────────────────────
# Seed data
# ────────────────────────────────────────────────────────────────────────────

# User-scope archival: durable facts about the user. Pulled in the structural
# style the agent uses when writing archival blocks: short labelled entries.
USER_ARCHIVAL_BLOCK = """\
- Account: Acme Industries (primary), Globex Corp (secondary)
- Acme Q3 renewal date: 2026-09-30, owner=Justin
- Globex contact: Maria Chen, maria.chen@globex.example
- Preferred meeting style: 30 minutes, agenda upfront, decisions in writing
- Tone: concise, no fluff, code over prose for engineering topics
"""

# Agent-scope archival: per-agent tunings for THIS agent + user pair.
AGENT_ARCHIVAL_BLOCK = """\
- Style for SubAgentX: use bullet lists, never write summaries longer than 200 words
- When asked about renewals, always quote the source row from the CRM, not paraphrase
- Calendar conflicts: prefer afternoon slots, never Mondays
"""

# Marginal-content blocks for floor calibration: one rare term buried in
# common-word filler. These should score below the chosen threshold.
NOISE_ARCHIVAL_USER = (
    "Last week the team talked about the things that the system is doing and how it could be doing things differently. "
    "It was a fine conversation overall. Quarterbacking was mentioned once in passing."
)


def _conversation_seed_data() -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Return (conv_id, title, [(part_type, content), ...]) tuples.

    Mixes clear topical matches against the archival/query suite ("Acme",
    "renewal"), partial matches (Globex, Maria), and off-topic noise.
    """
    return [
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Acme renewal planning Q3",
            [
                ("user", "When does the Acme renewal close again? I keep losing the date."),
                (AGENT_TEXT_PART_TYPE, "Acme Q3 renewal closes 2026-09-30. Owner is you."),
                ("user", "Great. Can we line up a 30-min call with Maria the week before?"),
                (
                    AGENT_TEXT_PART_TYPE,
                    "I'll suggest afternoon slots that week. Confirming after I check Maria's calendar.",
                ),
                ("user", "Perfect — send the agenda upfront like usual."),
            ],
        ),
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Globex onboarding checklist",
            [
                ("user", "Set up Globex Corp as secondary account in our records."),
                (AGENT_TEXT_PART_TYPE, "Added Globex Corp. Primary contact Maria Chen, maria.chen@globex.example."),
                ("user", "Schedule a kickoff call. Decisions need to be captured in writing per Maria's preference."),
                (
                    AGENT_TEXT_PART_TYPE,
                    "Kickoff scheduled. I'll send agenda + decision log template ahead of the call.",
                ),
                ("user", "Good."),
            ],
        ),
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Engineering migration plan",
            [
                ("user", "What's the rollout plan for the database migration?"),
                (AGENT_TEXT_PART_TYPE, "Three phases: shadow writes, dual reads, cutover. Each phase is one week."),
                ("user", "Risks?"),
                (
                    AGENT_TEXT_PART_TYPE,
                    "Mostly schema drift between regions. Mitigation: snapshot diff on each cutover step.",
                ),
            ],
        ),
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Weekly status — nothing relevant",
            [
                ("user", "Just a sanity check on the week ahead."),
                (AGENT_TEXT_PART_TYPE, "On track. Standups at 10, design review Thursday, no blockers reported."),
                ("user", "Cool, talk later."),
            ],
        ),
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Tone discussion",
            [
                ("user", "Can you keep the tone shorter? Less explanation, more answer."),
                (AGENT_TEXT_PART_TYPE, "Got it. I'll cut preamble and lead with the answer."),
                ("user", "Bullets for engineering, prose for everything else."),
                (AGENT_TEXT_PART_TYPE, "Will do."),
            ],
        ),
        (
            f"cal_conv_{uuid4().hex[:8]}",
            "Random morning chat",
            [
                ("user", "Morning."),
                (AGENT_TEXT_PART_TYPE, "Morning. What's on the docket?"),
                ("user", "Not much, just a couple of routine things to do today."),
                (AGENT_TEXT_PART_TYPE, "OK — flag anything that needs attention."),
            ],
        ),
    ]


_QUERY_SUITE = [
    "Acme Q3 renewal date",  # exact-phrase, should rank highest
    "Acme renewal",
    "Globex contact",
    "Maria Chen",
    "meeting style preference",
    "engineering migration",
    "user",  # single common word → should fall below floor
    "meeting",  # single common word → should fall below floor
    "what is the",  # stopword-heavy → should return nothing useful
]


# ────────────────────────────────────────────────────────────────────────────
# Calibration runner
# ────────────────────────────────────────────────────────────────────────────


async def _purge_existing_seeds() -> None:
    """Wipe any prior calibration data so reruns produce comparable scores."""
    db = await get_database()

    async with db.async_session_factory() as session:  # type: ignore[attr-defined]
        await session.execute(
            text("DELETE FROM memory_blocks WHERE owner_user_id IN (:uid, :noise_uid)"),
            {"uid": _CAL_USER_ID, "noise_uid": _NOISE_USER_ID},
        )
        await session.execute(
            text("DELETE FROM conversations WHERE user_id = :uid AND agent_id = :aid"),
            {"uid": _CAL_USER_ID, "aid": _CAL_AGENT_ID},
        )
        await session.commit()


async def _seed_archival() -> None:
    # User-scope archival block (single block; FTS ranks the whole block).
    await update_memory_block(_CAL_USER_ID, USER_ARCHIVAL_BLOCK, "archival")

    # Agent-scope archival block.
    await update_memory_block(
        _CAL_USER_ID,
        AGENT_ARCHIVAL_BLOCK,
        "archival",
        scope="agent",
        agent_id=_CAL_AGENT_ID,
    )


async def _seed_marginal_archival() -> None:
    """Persist marginal-content archival under a distinct user so it lives
    side-by-side with the primary content rather than clobbering it.

    The primary user holds exactly one user-scope archival block (the upsert
    constraint), so we use a sibling user for the floor-calibration sample.
    """
    await update_memory_block(_NOISE_USER_ID, NOISE_ARCHIVAL_USER, "archival")


async def _seed_conversations() -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for index, (conv_id, title, parts) in enumerate(_conversation_seed_data()):
        conv = ConversationData(
            id=conv_id,
            user_id=_CAL_USER_ID,
            title=title,
            agent_id=_CAL_AGENT_ID,
            created_at=now - timedelta(days=index + 1),
            updated_at=now - timedelta(hours=index),
            is_active=True,
        )
        db = await get_database()
        await db.create_conversation(conv)
        for seq, (part_type, content) in enumerate(parts):
            part = ConversationPartData(
                id=f"cal_part_{uuid4().hex[:12]}",
                conversation_id=conv_id,
                part_type=part_type,
                seq=seq,
                content=content,
                started_at=now - timedelta(days=index + 1, seconds=-seq),
            )
            await db.create_conversation_part(part)


async def _run_archival_queries() -> list[tuple[str, str, float, str]]:
    """Return (query, source, score, excerpt) rows ordered by score desc."""
    db = await get_database()
    rows: list[tuple[str, str, float, str]] = []
    for query in _QUERY_SUITE:
        primary = await db.recall_archival_blocks(
            _CAL_USER_ID,
            query,
            agent_id=_CAL_AGENT_ID,
            block_type="archival",
            limit=10,
            min_score=None,
        )
        if primary is not None:
            for match in primary:
                rows.append(
                    (
                        query,
                        f"archival/{match.subject_type}",
                        match.score,
                        match.content.strip().splitlines()[0][:80],
                    )
                )
        noise = await db.recall_archival_blocks(
            _NOISE_USER_ID,
            query,
            agent_id=None,
            block_type="archival",
            limit=10,
            min_score=None,
        )
        if noise is not None:
            for match in noise:
                rows.append(
                    (
                        query,
                        "archival/noise",
                        match.score,
                        match.content.strip()[:80],
                    )
                )
    return sorted(rows, key=lambda r: -r[2])


async def _run_conversation_queries() -> list[tuple[str, str, float, str]]:
    rows: list[tuple[str, str, float, str]] = []
    for query in _QUERY_SUITE:
        matches = await ConversationService.search_conversations_for_recall(
            query,
            user_id=_CAL_USER_ID,
            agent_id=_CAL_AGENT_ID,
            limit=10,
            min_score=None,
        )
        for match in matches:
            rows.append(
                (
                    query,
                    f"conversation:{match.conversation.title or match.conversation.id}",
                    match.score,
                    f"anchor_seq={match.anchor_seq}",
                )
            )
    return sorted(rows, key=lambda r: -r[2])


def _print_table(title: str, rows: list[tuple[str, str, float, str]]) -> None:
    print()
    print("=" * 110)
    print(title)
    print("=" * 110)
    print(f"{'query':<26}  {'source':<32}  {'score':>8}  excerpt")
    print("-" * 110)
    for query, source, score, excerpt in rows:
        print(f"{query[:25]:<26}  {source[:31]:<32}  {score:>8.4f}  {excerpt}")
    print("-" * 110)


async def main() -> int:
    global _CAL_AGENT_ID
    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL not set — abort.")
        return 1

    db = await get_database()
    agents = await db.list_agents()
    if not agents:
        print("No agents in the database — bootstrap a tenant first.")
        return 1
    _CAL_AGENT_ID = agents[0].id
    print(f"Using agent_id={_CAL_AGENT_ID} for calibration conversations.")

    print("Wiping any prior calibration data…")
    await _purge_existing_seeds()

    print("Seeding archival blocks…")
    await _seed_archival()
    await _seed_marginal_archival()

    print("Seeding conversations…")
    await _seed_conversations()

    print("Running archival query suite…")
    archival_rows = await _run_archival_queries()
    _print_table("ARCHIVAL recall — ts_rank scores", archival_rows)

    print("Running conversation query suite…")
    conv_rows = await _run_conversation_queries()
    _print_table("CONVERSATION recall — ts_rank scores", conv_rows)

    print()
    print("Pick a threshold above the noise tier (single common words /")
    print("stopword-heavy queries) but below the obvious-relevance tier.")
    print("Update MemoryPolicy.min_score in app/endpoints/shared.py.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
