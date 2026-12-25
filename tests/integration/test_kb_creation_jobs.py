"""Knowledge-base creation returns 202 with a batch job; the job publishes or keeps a visible failure.

PostgreSQL, the create routes, the batch store, the ingest/crawl workers, parsers, chunking and custody are real.
Only object storage, embeddings and the crawler's HTTP are deterministic stubs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch import refresh
from agentflow_core.batch.job_store import get_status, recover_stale_batch_jobs
from agentflow_core.database.connection import get_async_session, tenant_asyncpg_connection
from agentflow_core.database.migration_models import Agent, AgentKnowledgeBases
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import read_source_file_page
from agentflow_core.knowledge.sources import website
from agentflow_core.knowledge_bases import creation_runtime
from agentflow_core.knowledge_bases.creation_runtime import create_kb_instance, submit_website_creation_job
from agentflow_core.plugins.contracts import ScopeRef
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.test_kb_source_creation import pipeline as pipeline, run_creation_job

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

SEED = "https://docs.example.test/policies"
_DELETE_BINDINGS = sa.text("DELETE FROM scoped_resource_bindings WHERE resource_id = :id")


@pytest.fixture
def kb_admin_api(app_dependency_overrides, processing_tenant, pipeline, monkeypatch, tmp_path):
    """An admin client on the processing tenant; every KB and job it creates is removed afterwards."""
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "OPENROUTER_API_KEY")
    monkeypatch.chdir(tmp_path)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-creator"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )

    async def user():
        return principal

    app_dependency_overrides[get_current_user] = user
    created: list[str] = []
    yield SimpleNamespace(tenant=processing_tenant, created=created)


@pytest.fixture
async def cleanup(kb_admin_api):
    yield kb_admin_api
    async with get_async_session() as session:
        for kb_id in kb_admin_api.created:
            await session.execute(
                sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'kb_id' = :id"), {"id": kb_id}
            )
            await session.execute(_DELETE_BINDINGS, {"id": kb_id})
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb_id)})
        await session.commit()


async def _post(path: str, **kwargs):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        return await client.post(path, **kwargs)


async def _get(path: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path, **kwargs)


async def _kb_row(kb_id: str):
    async with get_async_session() as session:
        return (
            (
                await session.execute(
                    sa.text(
                        "SELECT (published_at IS NOT NULL AND archived_at IS NULL) AS is_active, "
                        "source_index_empty, config->'source_config' AS source_config, "
                        "config->>'embedding_model' AS embedding_model, (SELECT count(*) FROM "
                        "agent_knowledge_bases a WHERE a.knowledge_base_id = k.id) AS agents FROM "
                        "knowledge_bases k WHERE id = :id"
                    ),
                    {"id": UUID(kb_id)},
                )
            )
            .mappings()
            .one()
        )


async def _assignments(agent_id: str) -> set[str]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text("SELECT CAST(knowledge_base_id AS text) FROM agent_knowledge_bases WHERE agent_id = :id"),
            {"id": agent_id},
        )
        return {row[0] for row in rows}


@pytest.fixture
async def main_agent(source_kb):
    """MainAgent with one existing KB assignment that creation must leave exactly as it is."""
    existing_kb, _database = source_kb
    agent_id = f"main-agent-{uuid4()}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=UUID(existing_kb.id)))
        await session.commit()
    try:
        yield SimpleNamespace(id=agent_id, existing_kb_id=existing_kb.id)
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()


def _serve_website(monkeypatch, *, robots_disallow: bool = False) -> None:
    async def allow(url):
        return url

    async def fetch(_session, url, **_kwargs):
        if url.endswith("robots.txt"):
            text = "User-agent: *\nDisallow: /" if robots_disallow else "User-agent: *\nAllow: /"
            return SimpleNamespace(status=200, url=url, text=text, headers={"content-type": "text/plain"})
        status = 200 if url == SEED else 404
        text = "<html><title>Policies</title><main><p>Guests must follow the course policies.</p></main></html>"
        return SimpleNamespace(status=status, url=url, text=text, headers={"content-type": "text/html"})

    monkeypatch.setattr("agentflow_core.app.endpoints.knowledge_bases.create_from_url.assert_url_fetch_allowed", allow)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", allow)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", fetch)


async def _create_website(kb_admin_api, name: str):
    response = await _post(
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": name,
            "description": "Course policies",
            "website_url": SEED,
            "max_crawl_depth": "0",
            "crawl_delay": "0",
            "enable_llm_enrichment": "false",
        },
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert set(payload) == {"knowledge_base_id", "job_id"}
    kb_admin_api.created.append(payload["knowledge_base_id"])
    return payload


@pytest.mark.parametrize("source", ["files", "website"])
@pytest.mark.parametrize("visibility", [None, "private", "public"])
async def test_visibility_survives_publication_and_controls_peer_reads(
    cleanup, app_dependency_overrides, monkeypatch, source, visibility
):
    """A peer in the same tenant can discover and read only an explicitly shared KB."""
    _serve_website(monkeypatch)
    root = "/api/v1/knowledge-bases"
    name = f"visibility-{uuid4()}"
    data = {"name": name, "enable_llm_enrichment": "false"}
    if visibility is not None:
        data["visibility"] = visibility
    if source == "website":
        response = await _post(root + "/from-url", data={**data, "website_url": SEED, "max_crawl_depth": "0"})
    else:
        response = await _post(
            root, data=data, files={"files": ("policy.txt", b"Course policies for guests.", "text/plain")}
        )
    assert response.status_code == 202, response.text
    payload = response.json()
    kb_id = payload["knowledge_base_id"]
    cleanup.created.append(kb_id)
    await run_creation_job(payload["job_id"])
    detail_path = f"{root}/{kb_id}"
    public = visibility == "public"

    async def read_as(identity):
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id(identity), tenant_name=cleanup.tenant, token_scopes=()
        )
        app_dependency_overrides[get_current_user] = lambda: principal
        return await _get(detail_path)

    owner = await read_as("auth0|kb-creator")
    assert owner.status_code == 200, owner.text
    assert owner.json()["is_public"] is public
    peer = await read_as("auth0|kb-peer")
    assert peer.status_code == (200 if public else 404), peer.text
    catalog = await _get(root, params={"search": name})
    assert catalog.status_code == 200, catalog.text
    assert [row["id"] for row in catalog.json()] == ([kb_id] if public else [])
    if not public:
        assert (await _get(detail_path + "/sources")).status_code == 404
        denied = await _post(detail_path + "/search", json={"query": "course policies"})
        assert denied.status_code == 404, denied.text
        if source == "files":
            (original,) = (await read_source_file_page(kb_id=UUID(kb_id))).sources
            params = {"source": "knowledge_base", "kb_id": kb_id, "document_id": original.document_id}
            for path in ("viewer", "download"):
                assert (await _get(f"/api/v1/documents/{path}", params=params)).status_code == 404


async def test_file_creation_returns_job_and_publishes_without_any_agent_assignment(cleanup, main_agent):
    """202 + job; the worker activates the KB; MainAgent's existing assignments are untouched."""
    # The KB form omits the model when the user accepts the tenant's saved selection.
    selected = "openrouter/openai/text-embedding-3-small"
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE tenant_config SET llm_enabled_embedding_models = jsonb_build_array(CAST(:model AS text))"),
            {"model": selected},
        )
        await session.commit()
    response = await _post(
        "/api/v1/knowledge-bases",
        files=[("files", ("Supplier.txt", b"Supplier incident plans must cover recovery.", "text/plain"))],
        data={"name": f"queued-files-{uuid4()}", "description": "Supplier plans", "enable_llm_enrichment": "false"},
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert set(payload) == {"knowledge_base_id", "job_id"}
    kb_id = payload["knowledge_base_id"]
    cleanup.created.append(kb_id)

    queued = await _kb_row(kb_id)
    assert (queued["is_active"], queued["source_index_empty"], queued["source_config"]["processing_status"]) == (
        False,
        False,
        "queued",
    )
    assert [row.state for row in (await read_source_file_page(kb_id=UUID(kb_id))).sources] == ["queued"]
    assert (await get_status(payload["job_id"]))["status"] == "queued"

    await run_creation_job(payload["job_id"])

    assert (await get_status(payload["job_id"]))["status"] == "completed"
    published = await _kb_row(kb_id)
    assert (published["is_active"], published["source_index_empty"], published["agents"]) == (True, False, 0)
    assert published["embedding_model"] == selected
    assert published["source_config"]["processing_status"] == "ready"
    assert [row.state for row in (await read_source_file_page(kb_id=UUID(kb_id))).sources] == ["indexed"]
    assert await _assignments(main_agent.id) == {main_agent.existing_kb_id}
    status = await _get(f"/api/v1/batches/{payload['job_id']}")
    assert status.status_code == 200, status.text
    assert (status.json()["status"], status.json()["indexed_items"]) == ("completed", 1)


async def test_website_creation_returns_job_and_crawl_publishes_without_any_agent_assignment(
    cleanup, main_agent, monkeypatch
):
    _serve_website(monkeypatch)
    payload = await _create_website(cleanup, f"queued-site-{uuid4()}")
    assert (await _kb_row(payload["knowledge_base_id"]))["is_active"] is False

    await run_creation_job(payload["job_id"])

    job = await get_status(payload["job_id"])
    assert job["status"] == "completed", job["error"]
    published = await _kb_row(payload["knowledge_base_id"])
    assert (published["is_active"], published["source_index_empty"], published["agents"]) == (True, False, 0)
    assert published["source_config"]["processing_status"] == "ready"
    assert "refresh_finalization" not in published["source_config"]["website"]
    assert await _assignments(main_agent.id) == {main_agent.existing_kb_id}
    kb = await KnowledgeBase.load_from_database(payload["knowledge_base_id"])
    assert kb is not None
    try:
        assert await kb.vector_db.document_count() == 1
    finally:
        await kb.close()


async def test_failed_website_creation_stays_visible_with_its_error(cleanup, monkeypatch):
    """A robots.txt refusal fails the job and keeps the KB as a visible failed index, not a deleted row."""
    _serve_website(monkeypatch, robots_disallow=True)
    payload = await _create_website(cleanup, f"refused-site-{uuid4()}")

    await run_creation_job(payload["job_id"])

    job = await get_status(payload["job_id"])
    assert job["status"] == "failed"
    assert "disallows crawling" in job["error"]
    row = await _kb_row(payload["knowledge_base_id"])
    assert (row["is_active"], row["source_index_empty"]) == (False, True)
    assert row["source_config"]["processing_status"] == "failed"
    assert "disallows crawling" in row["source_config"]["website"]["processing_error"]
    assert row["source_config"]["website"]["needs_refresh"] is True
    listing = await _get("/api/v1/knowledge-bases", params={"management_view": "true"})
    assert listing.status_code == 200, listing.text
    [summary] = [item for item in listing.json() if item["id"] == payload["knowledge_base_id"]]
    assert (summary["index_state"], summary["processing_status"]) == ("empty", "failed")
    assert "disallows crawling" in summary["processing_error"]
    status = await _get(f"/api/v1/batches/{payload['job_id']}")
    assert status.json()["status"] == "failed" and "disallows crawling" in status.json()["error"]


async def test_failed_file_creation_keeps_every_original_with_its_error(cleanup):
    response = await _post(
        "/api/v1/knowledge-bases",
        files=[("files", ("Blank.txt", b"   \n", "text/plain"))],
        data={"name": f"blank-files-{uuid4()}", "description": "Blank", "enable_llm_enrichment": "false"},
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    cleanup.created.append(payload["knowledge_base_id"])

    await run_creation_job(payload["job_id"])

    job = await get_status(payload["job_id"])
    assert job["status"] == "failed"
    assert (
        job["error"]
        == "No searchable text. Check file errors. For scans, use a searchable PDF or choose a vision model."
    )
    row = await _kb_row(payload["knowledge_base_id"])
    assert (row["is_active"], row["source_index_empty"], row["source_config"]["processing_status"]) == (
        False,
        True,
        "failed",
    )
    [source] = (await read_source_file_page(kb_id=UUID(payload["knowledge_base_id"]))).sources
    assert (source.state, source.original_filename) == ("empty", "Blank.txt")
    listing = await _get("/api/v1/knowledge-bases", params={"management_view": "true"})
    assert payload["knowledge_base_id"] in {item["id"] for item in listing.json()}


@pytest.mark.parametrize("owned", [True, False], ids=["below-root", "at-root"])
async def test_scoped_creation_binds_the_knowledge_base_to_its_creation_scope(processing_tenant, owned):
    """A KB created below the root is owned by and bound to that scope; one created at the root is tenant-wide and
    bound to the root. The binding is written with the queued row, so the KB is available where it was created while
    its job runs and after it finishes."""
    from agentflow_core.budget.providers import tenant_budget_context

    scope = (
        ScopeRef(provider="external", scope_type="account", scope_id=f"account-{uuid4().hex[:8]}")
        if owned
        else ScopeRef(provider="external", scope_type="product", scope_id=f"product-{uuid4().hex[:8]}")
    )
    kb = create_kb_instance(
        name=f"scoped-{uuid4()}",
        description="",
        source_paths=[SEED],
        source_type="website",
        tags_list=[],
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=None,
        overlap_percentage=0.125,
        chunking_strategy="html",
        kb_meta=None,
        chunk_context_model=None,
        enrichment_schema=None,
        multi_vector_fields=None,
        reranker_model=None,
        default_title_alpha=None,
        default_field_alphas_map=None,
        tenant=processing_tenant,
        embedding_model="openai/text-embedding-3-small",
        is_public=True,
        created_by_user_id=canonical_test_user_id("auth0|kb-creator"),
        kb_id=str(uuid4()),
        source_config={"website": {"max_crawl_depth": 0, "crawl_delay": 0}},
        owner_scope=scope if owned else None,
    )
    job_id = None
    try:
        job_id = await submit_website_creation_job(
            kb=kb,
            user_id=canonical_test_user_id("auth0|kb-creator"),
            tenant_id=processing_tenant,
            budget_context=tenant_budget_context(processing_tenant),
            creation_scope=scope,
        )
        async with get_async_session() as session:
            owner = (
                await session.execute(
                    sa.text("SELECT owner_scope_type, owner_scope_id FROM knowledge_bases WHERE id = :id"),
                    {"id": UUID(kb.id)},
                )
            ).one()
            bindings = (
                await session.execute(
                    sa.text(
                        "SELECT provider, scope_type, scope_id, binding_action FROM scoped_resource_bindings "
                        "WHERE resource_type = 'knowledge_base' AND resource_id = :id"
                    ),
                    {"id": kb.id},
                )
            ).all()
        assert tuple(owner) == ((scope.scope_type, scope.scope_id) if owned else (None, None))
        assert [tuple(row) for row in bindings] == [("external", scope.scope_type, scope.scope_id, "add")]
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id = :id"), {"id": job_id})
            await session.execute(_DELETE_BINDINGS, {"id": kb.id})
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)})
            await session.commit()


class _WorkerDied(BaseException):
    """The worker process stops between checkpointing its items and finishing the job."""


async def test_worker_crash_mid_creation_is_recovered_by_the_batch_store(cleanup, pipeline, monkeypatch):
    response = await _post(
        "/api/v1/knowledge-bases",
        files=[
            ("files", ("One.txt", b"First supplier evidence for recovery.", "text/plain")),
            ("files", ("Two.txt", b"Second supplier evidence for the owner.", "text/plain")),
        ],
        data={"name": f"crashed-{uuid4()}", "description": "Crash", "enable_llm_enrichment": "false"},
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    kb_id, job_id = payload["knowledge_base_id"], payload["job_id"]
    cleanup.created.append(kb_id)
    # The worker dies as it starts the publication transaction that records the result and activates the KB.
    publish = refresh.save_results_in_session
    monkeypatch.setattr(refresh, "save_results_in_session", AsyncMock(side_effect=_WorkerDied()))

    with pytest.raises(_WorkerDied):
        await run_creation_job(job_id)

    assert (await get_status(job_id))["status"] == "processing"
    assert (await _kb_row(kb_id))["is_active"] is False
    embedded = len(pipeline.embeddings)
    assert embedded == 1
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at = :past WHERE id = :id"),
            {"past": datetime.now(timezone.utc) - timedelta(minutes=5), "id": job_id},
        )
        await session.commit()
    assert await recover_stale_batch_jobs() == 1
    assert (await get_status(job_id))["status"] == "queued"
    monkeypatch.setattr(refresh, "save_results_in_session", publish)

    await run_creation_job(job_id)

    assert (await get_status(job_id))["status"] == "completed"
    row = await _kb_row(kb_id)
    assert (row["is_active"], row["source_config"]["processing_status"]) == (True, "ready")
    assert [source.state for source in (await read_source_file_page(kb_id=UUID(kb_id))).sources] == [
        "indexed",
        "indexed",
    ]
    assert len(pipeline.embeddings) == embedded  # Recovery replays checkpoints without repeating provider work.


async def test_migration_finishes_inflight_web_process_creations(
    source_kb, processing_tenant, monkeypatch, _legacy_lifecycle_database
):
    """Rows stranded by the previous web-process creation paths are published or kept as visible failures."""
    path = Path(__file__).parents[2] / "agentflow_core/migrations/versions/0357_finish_inflight_kb_creations.py"
    spec = importlib.util.spec_from_file_location("finish_inflight_kb_creations", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    statements = []
    _kb, database = source_kb
    cases = {
        "published-website": ("website", "processing", "atomic-v1", True),
        "pending-website": ("website", "publish_pending", None, True),
        "queued-website": ("website", "queued", "atomic-v1", False),
        "cleanup-website": ("website", "cleanup_pending", "atomic-v1", False),
        "processing-file": ("file", "processing", None, False),
    }
    ids = {}
    try:
        for name, (source_type, status, protocol, chunks) in cases.items():
            kb = make_knowledge_base(
                name=f"inflight-{name}-{uuid4()}",
                description="In flight",
                tenant=processing_tenant,
                source_type=source_type,
                source_paths=[SEED] if source_type == "website" else [],
                source_config={"website": {"provisional_publication_protocol": protocol}}
                if source_type == "website" and protocol
                else {},
            )
            await kb.save_to_database(published=False, processing_status=status)
            ids[name] = kb.id
            if chunks:
                async with tenant_asyncpg_connection() as conn:
                    await conn.execute(
                        "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, source_file, s3_key, "
                        "chunk_metadata, created_at, updated_at, embedding_model) "
                        "VALUES ($1, $2, $3, 0, 'Evidence', $4, $4, '{}'::jsonb, now(), now(), "
                        "'openai/text-embedding-3-small')",
                        f"chunk-{name}-{uuid4()}",
                        UUID(kb.id),
                        f"doc-{name}",
                        SEED,
                    )
        with monkeypatch.context() as patch:
            patch.setattr(migration.op, "execute", statements.append)
            migration.upgrade()
        async with get_async_session() as session:
            for statement in statements:
                await session.execute(statement)
            await session.commit()
        rows = {name: await _kb_row(kb_id) for name, kb_id in ids.items()}
        for name in ("published-website", "pending-website"):
            assert (rows[name]["is_active"], rows[name]["source_config"]["processing_status"]) == (True, "ready")
            assert rows[name]["agents"] == 0
            assert "provisional_publication_protocol" not in rows[name]["source_config"].get("website", {})
        for name in ("queued-website", "cleanup-website", "processing-file"):
            assert (rows[name]["is_active"], rows[name]["source_index_empty"]) == (False, True)
            assert rows[name]["source_config"]["processing_status"] == "failed"
        for name in ("queued-website", "cleanup-website"):
            website = rows[name]["source_config"]["website"]
            assert website["needs_refresh"] is True and "interrupted" in website["processing_error"]
            assert "provisional_publication_protocol" not in website
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = ANY(:ids)"), {"ids": [UUID(i) for i in ids.values()]}
            )
            await session.commit()


async def _rows_named(name: str) -> int:
    async with get_async_session() as session:
        return await session.scalar(sa.text("SELECT count(*) FROM knowledge_bases WHERE name = :name"), {"name": name})


@pytest.mark.parametrize("route", ["files", "website"])
async def test_failure_between_row_custody_and_job_leaves_no_orphan_row(cleanup, pipeline, monkeypatch, route):
    """The KB row, its source custody and its job commit together; a failure before the job leaves nothing."""
    _serve_website(monkeypatch)
    monkeypatch.setattr(creation_runtime, "create_job_in_session", AsyncMock(side_effect=RuntimeError("db lost")))
    stored_before = set(pipeline.stored)
    name = f"orphan-{route}-{uuid4()}"
    if route == "files":
        response = await _post(
            "/api/v1/knowledge-bases",
            files=[("files", ("Orphan.txt", b"Supplier evidence that never gets a job.", "text/plain"))],
            data={"name": name, "description": "Orphan", "enable_llm_enrichment": "false"},
        )
    else:
        response = await _post(
            "/api/v1/knowledge-bases/from-url",
            data={"name": name, "website_url": SEED, "max_crawl_depth": "0", "crawl_delay": "0"},
        )
    assert response.status_code == 500
    assert await _rows_named(name) == 0
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM kb_source_files s WHERE NOT EXISTS "
                    "(SELECT 1 FROM knowledge_bases k WHERE k.id = s.kb_id)"
                )
            )
            == 0
        )
    # The request's compensation removes the originals it uploaded before the transaction.
    assert set(pipeline.stored) == stored_before


async def test_process_death_before_the_job_commits_leaves_no_row(processing_tenant, monkeypatch):
    from agentflow_core.budget.providers import tenant_budget_context

    monkeypatch.setattr(creation_runtime, "create_job_in_session", AsyncMock(side_effect=_WorkerDied()))
    name = f"died-{uuid4()}"
    kb = create_kb_instance(
        name=name,
        description="",
        source_paths=[SEED],
        source_type="website",
        tags_list=[],
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=None,
        overlap_percentage=0.125,
        chunking_strategy="html",
        kb_meta=None,
        chunk_context_model=None,
        enrichment_schema=None,
        multi_vector_fields=None,
        reranker_model=None,
        default_title_alpha=None,
        default_field_alphas_map=None,
        tenant=processing_tenant,
        embedding_model="openai/text-embedding-3-small",
        is_public=True,
        created_by_user_id=canonical_test_user_id("auth0|kb-creator"),
        owner_scope=None,
        kb_id=str(uuid4()),
        source_config={"website": {"max_crawl_depth": 0, "crawl_delay": 0}},
    )
    with pytest.raises(_WorkerDied):
        await submit_website_creation_job(
            kb=kb,
            user_id=canonical_test_user_id("auth0|kb-creator"),
            tenant_id=processing_tenant,
            budget_context=tenant_budget_context(processing_tenant),
            creation_scope=None,
        )
    assert await _rows_named(name) == 0


async def test_failed_website_creation_is_refreshed_in_place_after_the_cause_is_fixed(cleanup, monkeypatch):
    _serve_website(monkeypatch, robots_disallow=True)
    payload = await _create_website(cleanup, f"retry-site-{uuid4()}")
    kb_id = payload["knowledge_base_id"]
    await run_creation_job(payload["job_id"])
    assert (await get_status(payload["job_id"]))["status"] == "failed"

    _serve_website(monkeypatch)  # The site owner fixes robots.txt.
    response = await _post(f"/api/v1/knowledge-bases/{kb_id}/refresh")
    assert response.status_code == 202, response.text
    refresh_job = response.json()["job_id"]
    status = await _get(f"/api/v1/batches/{refresh_job}")
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "queued"

    await run_creation_job(refresh_job)

    job = await get_status(refresh_job)
    assert job["status"] == "completed", job["error"]
    row = await _kb_row(kb_id)
    assert (row["is_active"], row["source_index_empty"], row["agents"]) == (True, False, 0)
    assert row["source_config"]["processing_status"] == "ready"
    assert "processing_error" not in row["source_config"]["website"]
    assert "needs_refresh" not in row["source_config"]["website"]
    status = await _get(f"/api/v1/batches/{refresh_job}")
    assert status.json()["status"] == "completed"
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    try:
        assert await kb.vector_db.document_count() == 1
    finally:
        await kb.close()


async def test_failed_file_creation_is_retried_in_place(cleanup, pipeline, monkeypatch):
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    working_embed = LiteLLMEmbedder.embed_documents

    async def unavailable(_self, _documents, batch_size=256):
        raise RuntimeError("embedding provider unavailable")

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", unavailable)
    response = await _post(
        "/api/v1/knowledge-bases",
        files=[("files", ("Retry.txt", b"Supplier recovery evidence for the retry.", "text/plain"))],
        data={"name": f"retry-files-{uuid4()}", "description": "Retry", "enable_llm_enrichment": "false"},
    )
    assert response.status_code == 202, response.text
    kb_id, job_id = response.json()["knowledge_base_id"], response.json()["job_id"]
    cleanup.created.append(kb_id)
    await run_creation_job(job_id)
    assert (await get_status(job_id))["status"] == "failed"
    row = await _kb_row(kb_id)
    assert (row["is_active"], row["source_index_empty"]) == (False, True)
    [source] = (await read_source_file_page(kb_id=UUID(kb_id))).sources
    assert source.state == "failed"

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", working_embed)
    retry = await _post(
        f"/api/v1/knowledge-bases/{kb_id}/sources/retry",
        json={"sources": [{"document_id": source.document_id, "generation": str(source.generation)}]},
    )
    assert retry.status_code == 202, retry.text
    await run_creation_job(retry.json()["job_id"])

    assert (await get_status(retry.json()["job_id"]))["status"] == "completed"
    row = await _kb_row(kb_id)
    assert (row["is_active"], row["source_index_empty"], row["agents"]) == (True, False, 0)
    assert [item.state for item in (await read_source_file_page(kb_id=UUID(kb_id))).sources] == ["indexed"]


async def _patch(path: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.patch(path, **kwargs)


async def _published_website(kb_admin_api, monkeypatch, name: str) -> str:
    _serve_website(monkeypatch)
    payload = await _create_website(kb_admin_api, name)
    await run_creation_job(payload["job_id"])
    assert (await get_status(payload["job_id"]))["status"] == "completed"
    return payload["knowledge_base_id"]


@pytest.mark.parametrize("legacy_force", [False, True])
async def test_refresh_started_before_an_edit_keeps_the_edit_and_its_refresh_requirement(
    cleanup, monkeypatch, legacy_force
):
    """A PATCH that lands while the refresh crawls survives the refresh's status writes.

    The crawl ran with the old crawl limit, so the refresh still reports the edited setting as needing a refresh.
    """
    kb_id = await _published_website(cleanup, monkeypatch, f"edited-mid-crawl-{uuid4()}")
    response = await _post(f"/api/v1/knowledge-bases/{kb_id}/refresh")
    assert response.status_code == 202, response.text
    refresh_job = response.json()["job_id"]
    if legacy_force:
        async with get_async_session() as session:
            await session.execute(
                sa.text(
                    "UPDATE batch_jobs SET metadata = jsonb_set(metadata, '{config,force}', '\"true\"') WHERE id = :id"
                ),
                {"id": refresh_job},
            )
            await session.commit()

    edits: list[int] = []
    crawl = website.fetch_text_with_safe_redirects

    async def fetch_with_edit(session, url, **kwargs):
        if url == SEED and not edits:
            edit = await _patch(
                f"/api/v1/knowledge-bases/{kb_id}",
                json={"description": "Edited during the crawl", "max_crawl_pages": 7},
            )
            edits.append(edit.status_code)
        return await crawl(session, url, **kwargs)

    monkeypatch.setattr(website, "fetch_text_with_safe_redirects", fetch_with_edit)

    await run_creation_job(refresh_job)

    assert edits == [200]
    job = await get_status(refresh_job)
    assert job["status"] == "completed", job["error"]
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    assert kb.description == "Edited during the crawl"
    website_config = kb.source_config["website"]
    assert website_config["max_crawl_pages"] == 7
    assert kb.source_config["processing_status"] == "ready"
    assert website_config["needs_refresh"] is True
    assert "max_crawl_pages" in website_config["refresh_required_settings"]
    assert "refresh_finalization" not in website_config


async def test_edit_conflicts_only_with_a_write_committed_between_its_read_and_its_write(cleanup, monkeypatch):
    """The PATCH that read a row since rewritten is refused whole with 409; the retry applies."""
    from agentflow_core.app.endpoints.knowledge_bases import update
    from agentflow_core.knowledge.processing_status import write_processing_status

    kb_id = await _published_website(cleanup, monkeypatch, f"conflicting-edit-{uuid4()}")
    authorize = update.get_authorized_kb_from_database
    interleaved: list[str] = []

    async def read_then_concurrent_write(*args, **kwargs):
        kb = await authorize(*args, **kwargs)
        if not interleaved:
            async with get_async_session() as session:
                await write_processing_status(session, kb_id, "processing")
                await session.commit()
            interleaved.append(kb_id)
        return kb

    monkeypatch.setattr(update, "get_authorized_kb_from_database", read_then_concurrent_write)
    edit = {"description": "Conflicting edit", "chunk_size": 900}

    refused = await _patch(f"/api/v1/knowledge-bases/{kb_id}", json=edit)

    assert refused.status_code == 409, refused.text
    assert refused.json() == {
        "request_id": refused.headers["X-Request-ID"],
        "code": "knowledge_base_changed",
        "message": "This knowledge base changed while your update was being saved. Reload it and try again.",
        "details": {"knowledge_base_id": kb_id},
        "detail": {
            "code": "knowledge_base_changed",
            "error_code": "knowledge_base_changed",
            "message": "This knowledge base changed while your update was being saved. Reload it and try again.",
            "knowledge_base_id": kb_id,
        },
    }
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    assert (kb.description, kb.chunk_size, kb.source_config["processing_status"]) == (
        "Course policies",
        None,
        "processing",
    )
    assert "needs_reindex" not in kb.source_config

    retried = await _patch(f"/api/v1/knowledge-bases/{kb_id}", json=edit)

    assert retried.status_code == 200, retried.text
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    assert (kb.description, kb.chunk_size, kb.source_config["processing_status"]) == (
        "Conflicting edit",
        900,
        "processing",
    )
    assert kb.source_config["needs_reindex"] is True
