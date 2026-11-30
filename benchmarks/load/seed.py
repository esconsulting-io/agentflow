#!/usr/bin/env python3
"""Seed the state the load profiles need, and write down what was seeded.

- Conversations are created through the API so ownership and grants match what
  a real caller produces. Their message parts are written through the database
  layer, which a deployed environment does not expose: ``--api-only`` leaves
  the conversations empty there.
- Cycles flagged ``seed`` in ``cycles.json`` get one persistent object each, so
  the read profile has an identifier for their routes.
- The tenant's budget authority is enrolled, so the budget routes answer
  without a chat turn having run first.

Re-running tops the tenant up instead of duplicating. ``--manifest`` records the
dataset so each result can say what it was measured against.
"""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID, uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from benchmarks.load.cycles import SEED_UNIQUE, load_cycles, render  # noqa: E402
from tests.fixtures.knowledge_bases import make_knowledge_base

TITLE_PREFIX = "Load test conversation "
PAGE_SIZE = 100


async def existing_titles(client: httpx.AsyncClient) -> set[str]:
    titles: set[str] = set()
    params: dict[str, str | int] = {"limit": PAGE_SIZE}
    while True:
        response = await client.get("/api/v1/conversations", params=params)
        response.raise_for_status()
        body = response.json()
        page = body["conversations"]
        titles.update(item["title"] for item in page if (item.get("title") or "").startswith(TITLE_PREFIX))
        if not body["has_more"]:
            return titles
        cursor = body["next_cursor"]
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("Conversation page with has_more requires next_cursor")
        params["cursor"] = cursor


async def write_turns(conversation_id: str, *, turns: int, started_at: datetime) -> None:
    # Imported here so --api-only needs no database configuration.
    from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
    from framework.database.connection import get_database

    database = await get_database()
    if database is None:
        raise RuntimeError("DATABASE_URL and TENANT must point at the load-test tenant database, or pass --api-only")
    for turn in range(turns):
        call_id = f"call_load_{uuid4().hex[:12]}"
        await database.create_conversation_part(
            ConversationPartData(
                id=f"load_user_{uuid4().hex[:12]}",
                conversation_id=conversation_id,
                part_type="user",
                seq=turn * 2,
                content=f"Load test question {turn}",
                started_at=started_at + timedelta(seconds=turn * 10),
            )
        )
        await database.create_conversation_part(
            ConversationPartData(
                id=f"load_agent_{uuid4().hex[:12]}",
                conversation_id=conversation_id,
                part_type=AGENT_TEXT_PART_TYPE,
                seq=turn * 2 + 1,
                call_id=call_id,
                root_call_id=call_id,
                content=f"Load test answer {turn}",
                started_at=started_at + timedelta(seconds=turn * 10 + 2),
            )
        )


async def seed_source_inventory() -> str:
    """Create database-only inventory state; object-storage downloads are provider-bound."""
    import sqlalchemy as sa

    from framework.database.connection import get_async_session
    from framework.knowledge.source_files import SourceFileInput, register_source_files_in_session

    name = "Load test source inventory"
    async with get_async_session() as session:
        existing = await session.scalar(sa.text("SELECT id FROM knowledge_bases WHERE name=:name"), {"name": name})
    if existing is not None:
        return str(existing)
    kb = make_knowledge_base(
        name=name,
        description="Database-only load fixture; no object-storage proof",
        tenant=os.environ["TENANT"],
        is_public=True,
    )
    await kb.save_to_database()
    async with get_async_session() as session:
        await register_source_files_in_session(
            session,
            kb_id=UUID(kb.id),
            state="uploaded",
            sources=[
                SourceFileInput(
                    document_id="load-inventory",
                    object_key=f"knowledge_bases/{kb.id}/load-inventory.txt",
                    source_file="load-inventory.txt",
                    original_filename="load-inventory.txt",
                    media_type="text/plain",
                )
            ],
        )
        await session.commit()
    return kb.id


async def seed_attachment_metadata(client: httpx.AsyncClient) -> str:
    """Seed display metadata only; the load profile does not read object storage."""
    from framework.attachments import save_attachment_metadata

    filename = "load-test-metadata.txt"
    response = await client.get("/api/v1/attachments", params={"query": filename, "limit": 1})
    attachments = response.raise_for_status().json()["attachments"]
    if attachments:
        return attachments[0]["file_id"]
    response = await client.get("/api/v1/conversations", params={"limit": 1})
    conversations = response.raise_for_status().json()["conversations"]
    if not conversations:
        raise RuntimeError("The attachment metadata fixture requires a seeded conversation")
    file_id = str(uuid4())
    await save_attachment_metadata(
        {
            "file_id": file_id,
            "conversation_id": conversations[0]["id"],
            "original_name": filename,
            "file_type": ".txt",
            "file_size": 0,
            "content_type": "text/plain",
            "estimated_tokens": 0,
            "summary": "Database-only attachment metadata load fixture; no stored bytes.",
        }
    )
    return file_id


async def seed_evaluation_reads(agent_id: str) -> dict[str, str]:
    """Persist an explicitly cancelled run for database-only reads; dispatch no model calls."""
    from sqlalchemy import select

    from app.middleware.auth0_middleware import _get_dev_user
    from framework.database.connection import get_async_session
    from framework.database.migration_models import EvaluationQuestionSet
    from framework.evals.datasets import EvaluationQuestionInput, QuestionTurn
    from framework.llm.reasoning import ReasoningConfig
    from framework.services.evaluation_run_service import (
        EvaluationModelConfig,
        EvaluationQuestionSetInput,
        EvaluationRunService,
    )

    principal = await _get_dev_user()
    async with get_async_session() as session:
        question_set_id = await session.scalar(
            select(EvaluationQuestionSet.id).where(EvaluationQuestionSet.name == "Load test evaluation reads")
        )
    if question_set_id is None:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=principal.user_id,
            question_set=EvaluationQuestionSetInput(
                name="Load test evaluation reads",
                questions=[
                    EvaluationQuestionInput(turns=[QuestionTurn(question="Load fixture", expected_answer="Not run")])
                ],
            ),
        )
    model = EvaluationModelConfig(model_id="anthropic/claude-sonnet-4-6", reasoning=ReasoningConfig())
    run_id = await EvaluationRunService.create_run(
        question_set_ids=[question_set_id],
        agent_id=agent_id,
        candidates=[model],
        judge_agent_id=agent_id,
        judge=model,
        execution_principal=principal,
        idempotency_key=f"load-reads-{question_set_id}",
    )
    await EvaluationRunService.cancel_run(run_id=run_id)
    return {"question_set_id": question_set_id, "run_id": run_id}


async def seed(
    *,
    base_url: str,
    headers: dict[str, str],
    conversations: int,
    turns: int,
    agent_name: str,
    api_only: bool,
) -> dict[str, Any]:
    """Seed the tenant and return the dataset manifest."""
    local_fixtures = False
    if not api_only and os.getenv("ENVIRONMENT") == "local" and os.getenv("DEV_AUTH_BYPASS") == "true":
        from sqlalchemy import text

        from framework.database.connection import get_async_session

        async with get_async_session() as session:
            marker = await session.scalar(text("SELECT current_setting('agentflow_load.run', true)"))
        local_fixtures = marker is not None and marker != ""
    inventory_kb_id = None if api_only else await seed_source_inventory()
    created = 0
    seeded_objects = []
    attachment_metadata_id = None
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=60) as client:
        agents = (await client.get("/api/v1/agents")).raise_for_status().json()
        agent_id = next(agent["id"] for agent in agents if agent["name"] == agent_name)
        evaluation_reads = await seed_evaluation_reads(agent_id) if local_fixtures else None
        present = await existing_titles(client)
        for index in range(conversations):
            title = f"{TITLE_PREFIX}{index:04d}"
            if title in present:
                continue
            response = await client.post("/api/v1/conversations", json={"agent_id": agent_id, "title": title})
            response.raise_for_status()
            if not api_only:
                started_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=conversations - index)
                await write_turns(response.json()["conversation"]["id"], turns=turns, started_at=started_at)
            created += 1

        for cycle in load_cycles():
            if not cycle.get("seed"):
                continue
            create = cycle["steps"][0]
            variables = {"agent_id": agent_id, "unique": SEED_UNIQUE}
            response = await client.request(
                create["method"], render(create["path"], variables), json=render(create["body"], variables)
            )
            # A conflict means an earlier run already created it.
            if response.status_code != httpx.codes.CONFLICT:
                response.raise_for_status()
            seeded_objects.append(cycle["name"])

        if not api_only:
            attachment_metadata_id = await seed_attachment_metadata(client)

        # Without an enrolled authority the budget routes answer 503 until the first chat turn.
        (await client.post("/api/v1/admin/budget/prepare")).raise_for_status()
    return {
        "evaluation_reads": evaluation_reads,
        "conversations": conversations,
        "conversations_created_this_run": created,
        "turns_per_conversation": 0 if api_only else turns,
        "seeded_objects": seeded_objects,
        "budget_authority": "enrolled",
        "source_inventory_kb_id": inventory_kb_id,
        "attachment_metadata_id": attachment_metadata_id,
    }


async def refresh_reporting() -> None:
    """Run the normal reporting worker before measuring the worker-free API."""
    from framework.billing.usage_summary import handle_usage_summary_daily
    from framework.database.connection import close_database, tenant_context

    tenant = os.environ["TENANT"]
    try:
        async with tenant_context(tenant):
            await handle_usage_summary_daily(tenant, {})
    finally:
        await close_database()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--conversations", type=int, default=200)
    parser.add_argument("--turns", type=int, default=3, help="User/agent message pairs per conversation")
    parser.add_argument("--agent-name", default="MainAgent")
    parser.add_argument("--tenant", help="x-agentflow-tenant header for local dev-bypass servers")
    parser.add_argument("--api-only", action="store_true", help="No database access: conversations stay empty")
    parser.add_argument("--manifest", type=Path, help="Write the dataset manifest here")
    parser.add_argument("--refresh-reporting", action="store_true", help="Refresh local reporting coverage only")
    args = parser.parse_args()
    if args.refresh_reporting:
        if args.api_only:
            parser.error("--refresh-reporting requires the disposable local database")
        asyncio.run(refresh_reporting())
        return 0
    headers = {}
    if os.getenv("AUTH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['AUTH_TOKEN']}"
    if args.tenant:
        headers["x-agentflow-tenant"] = args.tenant
    manifest = asyncio.run(
        seed(
            base_url=args.base_url,
            headers=headers,
            conversations=args.conversations,
            turns=args.turns,
            agent_name=args.agent_name,
            api_only=args.api_only,
        )
    )
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    print(
        f"Seeded {manifest['conversations']} conversations ({manifest['conversations_created_this_run']} new, "
        f"{manifest['turns_per_conversation']} turns each) and {len(manifest['seeded_objects'])} objects"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
