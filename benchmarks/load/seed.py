#!/usr/bin/env python3
"""Seed the state the load profiles need, and write down what was seeded.

- Conversations are created through the API so ownership and grants match what
  a real caller produces. Their history comes from real chat turns through the
  same API, so every message is written by the turn that owns it, as in
  production. Locally that is the stand-in provider; ``--api-only`` leaves the
  conversations empty so a deployed environment's real model is never called.
- Cycles flagged ``seed`` in ``cycles.json`` get one persistent object each, so
  the read profile has an identifier for their routes.
- The tenant's budget authority is enrolled, so the budget routes answer
  without a chat turn having run first.

Re-running tops the tenant up instead of duplicating. ``--manifest`` records the
dataset so each result can say what it was measured against.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID, uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from benchmarks.load.chat_events import COMPLETED, FAILED, INCOMPLETE, parse_events, turn_outcome  # noqa: E402
from benchmarks.load.cycles import SEED_UNIQUE, load_cycles, render  # noqa: E402
from tests.fixtures.knowledge_bases import make_knowledge_base

TITLE_PREFIX = "Load test conversation "
PAGE_SIZE = 100
SEED_CONCURRENCY = 4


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


async def detached_run_outcome(client: httpx.AsyncClient, conversation_id: str, events: list[dict[str, Any]]) -> str:
    """Outcome of a turn whose live stream detached: the run goes on, so wait for the status it records.

    Sending the turn again meanwhile is refused with 409, because the conversation still has an active run.
    """
    run_id = next((event["run_id"] for event in reversed(events) if event.get("run_id")), None)
    if run_id is None:
        return INCOMPLETE
    async with asyncio.timeout(120):
        while True:
            response = await client.get(f"/api/v1/conversations/{conversation_id}/runs/{run_id}")
            response.raise_for_status()
            status = response.json()["status"]
            if status in {"completed", "failed", "cancelled"}:
                return status
            await asyncio.sleep(0.5)


async def write_turns(client: httpx.AsyncClient, agent_id: str, conversation_id: str, *, turns: int) -> None:
    """Give the conversation ``turns`` question/answer pairs by running real chat turns.

    The answers are generated output, which only the turn that owns the conversation may write
    (``framework/agents/response_write_fences.py``). Writing them any other way is refused.
    """
    for turn in range(turns):
        # One retry: a transient failure (a database connection refused under load, say) should not void a
        # 600-turn seed. A turn that fails twice is a real problem and stops the run.
        for attempt in (1, 2):
            response = await client.post(
                f"/api/v1/agents/{agent_id}/chat",
                json={
                    "message": f"Load test question {turn}",
                    "conversation_id": conversation_id,
                    "message_id": f"load_{uuid4().hex}",
                    "stream": True,
                },
                timeout=120,
            )
            events = parse_events(response.text) if response.is_success else []
            outcome = turn_outcome(events, None) if response.is_success else FAILED
            if any(event["type"] == "stream_detached" for event in events):
                outcome = await detached_run_outcome(client, conversation_id, events)
            if outcome == COMPLETED:
                break
            problem = f"Seed turn {turn} in {conversation_id} ended as {outcome} (HTTP {response.status_code})"
            if attempt == 2:
                raise RuntimeError(problem)
            print(f"warning: {problem}; retrying once", file=sys.stderr)


async def seed_source_inventory() -> str:
    """Create database-only inventory state; object-storage downloads are provider-bound."""
    import sqlalchemy as sa

    from agentflow_core.database.connection import get_async_session
    from agentflow_core.knowledge.source_files import SourceFileInput, register_source_files_in_session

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


async def seed_icon(client: httpx.AsyncClient) -> str:
    """Keep one real, database-backed PNG available for the icon image read."""
    from io import BytesIO

    from PIL import Image

    icons = (await client.get("/api/v1/icons")).raise_for_status().json()["icons"]
    if icons:
        return icons[0]["id"]
    png = BytesIO()
    Image.new("RGBA", (64, 64), (37, 99, 235, 255)).save(png, format="PNG")
    response = await client.post(
        "/api/v1/icons",
        data={"name": "Load test icon"},
        files={"file": ("load-test-icon.png", png.getvalue(), "image/png")},
    )
    return response.raise_for_status().json()["id"]


async def seed_attachment_metadata(client: httpx.AsyncClient) -> str:
    """Seed display metadata only; the load profile does not read object storage."""
    from agentflow_core.attachments import save_attachment_metadata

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

    from agentflow_core.app.middleware.auth.dependencies import _get_dev_user
    from agentflow_core.database.connection import get_async_session
    from agentflow_core.database.migration_models import EvaluationQuestionSet
    from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
    from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
    from agentflow_core.evals.run_models import EvaluationModelConfig
    from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
    from agentflow_core.llm.reasoning import ReasoningConfig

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

        from agentflow_core.database.connection import get_async_session

        async with get_async_session() as session:
            marker = await session.scalar(text("SELECT current_setting('agentflow_load.run', true)"))
        local_fixtures = marker is not None and marker != ""
    inventory_kb_id = None if api_only else await seed_source_inventory()
    seeded_objects = []
    attachment_metadata_id = None
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=60) as client:
        agents = (await client.get("/api/v1/agents")).raise_for_status().json()
        agent_id = next(agent["id"] for agent in agents if agent["name"] == agent_name)
        evaluation_reads = await seed_evaluation_reads(agent_id) if local_fixtures else None
        if local_fixtures and os.getenv("DECISION_INBOX_ENABLED") == "true":
            response = await client.post(
                "/api/v1/decision-requests",
                json={
                    "title": "Choose a time",
                    "source": "Load test",
                    "options": [{"id": "am", "label": "Morning"}, {"id": "pm", "label": "Afternoon"}],
                    "idempotency_key": "load-test-read-path",
                },
            )
            response.raise_for_status()
            seeded_objects.append("decision_request")
        icon_asset_id = await seed_icon(client)
        present = await existing_titles(client)
        # Conversations run their turns side by side; a conversation's own turns run in order.
        # Kept under the per-user stream cap (MAX_SSE_CONNECTIONS_PER_USER, default 10).
        slots = asyncio.Semaphore(SEED_CONCURRENCY)

        async def create(title: str) -> None:
            async with slots:
                response = await client.post("/api/v1/conversations", json={"agent_id": agent_id, "title": title})
                response.raise_for_status()
                if not api_only:
                    await write_turns(client, agent_id, response.json()["conversation"]["id"], turns=turns)

        missing = [f"{TITLE_PREFIX}{index:04d}" for index in range(conversations)]
        missing = [title for title in missing if title not in present]
        await asyncio.gather(*(create(title) for title in missing))
        created = len(missing)

        for cycle in load_cycles():
            if not cycle.get("seed"):
                continue
            create_step = cycle["steps"][0]
            variables = {"agent_id": agent_id, "unique": SEED_UNIQUE}
            response = await client.request(
                create_step["method"],
                render(create_step["path"], variables),
                json=render(create_step["body"], variables),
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
        "icon_asset_id": icon_asset_id,
    }


async def refresh_reporting() -> None:
    """Run the normal reporting worker before measuring the worker-free API."""
    from agentflow_core.billing.usage_summary import handle_usage_summary_daily
    from agentflow_core.database.connection import close_database, tenant_context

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
