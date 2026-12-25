"""Multi-KB search contract seam test: app through real Postgres.

FastAPI response-model validation of payloads the real handler produces is a
seam session-mocked unit tests structurally cannot see — the strict search
contract rejecting multi-KB fusion's own evidence-budget metadata shipped as
a live 500 during the 2026-08 KB campaign, which this branch fixes.

Requires a disposable tenant database:

    DATABASE_URL=postgresql://...  TENANT=<scratch_tenant> \
        uv run pytest tests/integration/test_kb_search_contract_seams.py
"""

from __future__ import annotations

import json
import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_async_session, set_current_tenant
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]

TENANT = os.getenv("TENANT", "")


@pytest.fixture(autouse=True)
def _tenant_with_embedding_policy(monkeypatch: pytest.MonkeyPatch):
    set_current_tenant(TENANT)
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={DEFAULT_EMBEDDING_MODEL}))
    yield
    set_current_tenant(None)


async def test_multi_kb_search_serializes_the_fused_contract(app_dependency_overrides) -> None:
    """POST /knowledge-bases/search end to end: real rows, real fusion, and the
    strict response model validating the handler's own payload. A metadata
    field fusion emits that the contract does not declare fails here as a 500."""
    from agentflow_core.app.asgi import app
    from agentflow_core.app.middleware.auth import get_current_user

    marker = uuid.uuid4().hex[:8]
    contents = {
        f"seam-search-a-{marker}": "The quantum flux capacitor carries serial QFX-9931.",
        f"seam-search-b-{marker}": "Quantum flux readings are recorded in the maintenance ledger.",
    }
    kb_ids: list[str] = []
    fingerprints: list[str] = []
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|integration-seams"),
        email="seams@example.com",
        tenant_name=TENANT,
    )

    async def _current_user():
        set_current_tenant(TENANT)
        return principal

    app_dependency_overrides[get_current_user] = _current_user
    try:
        for name, _content in contents.items():
            kb = make_knowledge_base(
                name=name,
                description="integration seam KB",
                tenant=TENANT,
                source_paths=["notes.txt"],
                is_public=True,
                created_by_user_id="integration-seams",
            )
            await kb.save_to_database()
            kb_ids.append(str(kb.id))
            fingerprints.append(build_kb_cache_fingerprint(kb))

        async with get_async_session() as session:
            for kb_id, content, fingerprint in zip(kb_ids, contents.values(), fingerprints, strict=True):
                document_id = uuid.uuid4().hex
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO kb_documents
                            (id, kb_id, document_id, chunk_index, content, chunk_metadata, source_file, s3_key,
                             kb_cache_fingerprint, embedding_model)
                        VALUES (:id, CAST(:kb_id AS uuid), :document_id, 0, :content,
                                CAST(:metadata AS jsonb), :source_file, :s3_key, :fingerprint,
                                'openai/text-embedding-3-small')
                        """
                    ),
                    {
                        "id": f"{kb_id}:{document_id}:0",
                        "kb_id": kb_id,
                        "document_id": document_id,
                        "content": content,
                        "metadata": json.dumps(
                            {"chunk_index": 0, "file_name": "notes.txt", "kb_cache_fingerprint": fingerprint}
                        ),
                        "source_file": "notes.txt",
                        "s3_key": f"knowledge_bases/{kb_id}/notes.txt",
                        "fingerprint": fingerprint,
                    },
                )
            await session.commit()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/knowledge-bases/search",
                json={"query": "quantum flux", "search_type": "keyword", "limit": 5, "kb_ids": kb_ids},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        kb_names = {doc["metadata"].get("kb_name") for doc in body["documents"]}
        assert set(contents.keys()) <= kb_names
        metadata = body["search_metadata"]
        assert metadata["fusion_method"] == "reciprocal_rank_fusion"
        assert metadata["truncated"] is False
        assert {timing["kb_name"] for timing in metadata["kb_timings"]} == set(contents)
        assert all(timing["duration_ms"] is None for timing in metadata["kb_timings"])
        assert all(timing["result_count"] == 1 for timing in metadata["kb_timings"])
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": kb_ids},
            )
            await session.commit()


async def test_multi_kb_search_has_one_shape_and_fails_whole_for_any_unreadable_kb(app_dependency_overrides) -> None:
    """Fails when a one-KB selection answers in a different shape, when an unreadable or unknown KB is silently
    dropped instead of failing the whole request with 404, or when a non-UUID or repeated KB id is accepted."""
    from agentflow_core.app.asgi import app
    from agentflow_core.app.middleware.auth import get_current_user

    marker = uuid.uuid4().hex[:8]
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|integration-seams-reader"),
        email="seams-reader@example.com",
        tenant_name=TENANT,
    )

    async def _current_user():
        set_current_tenant(TENANT)
        return principal

    kb_ids: list[str] = []
    app_dependency_overrides[get_current_user] = _current_user
    try:
        for name, is_public in ((f"seam-readable-{marker}", True), (f"seam-private-{marker}", False)):
            kb = make_knowledge_base(
                name=name,
                description="integration seam KB",
                tenant=TENANT,
                source_paths=["notes.txt"],
                is_public=is_public,
                created_by_user_id=canonical_test_user_id("auth0|integration-seams-owner"),
            )
            await kb.save_to_database()
            kb_ids.append(str(kb.id))
        readable, private = kb_ids

        async def search(ids: list[str]):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                return await client.post(
                    "/api/v1/knowledge-bases/search",
                    json={"query": "quantum flux", "search_type": "keyword", "limit": 5, "kb_ids": ids},
                )

        single = await search([readable])
        assert single.status_code == 200, single.text
        assert {"per_kb_limit": 5, "fusion_method": "reciprocal_rank_fusion"}.items() <= single.json()[
            "search_metadata"
        ].items()
        for ids in ([readable, private], [readable, str(uuid.uuid4())]):
            refused = await search(ids)
            assert (refused.status_code, refused.json()["code"]) == (404, "knowledge_bases_unavailable")
        for ids in ([readable, "seam-readable"], [readable, readable]):
            assert (await search(ids)).status_code == 422
    finally:
        async with get_async_session() as session:
            await session.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": kb_ids},
            )
            await session.commit()
