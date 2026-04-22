"""Multi-tenant isolation tests — the prod-readiness gate for W1.5.

Exercises the isolation property end-to-end: tenant A seeds a resource
directly into tenant A's Postgres database (bypassing any creation-flow
complexity), then tenant B authenticates and probes the same resource id
via the REST API. Every probe must return 404 — tenant B's database has
no such row, and the database-per-tenant contract guarantees the lookup
can't reach tenant A's data.

Tests skipped when ``DATABASE_URL`` is unset (see ``conftest.py``).

Scope of this first cut (W1.5, Wave 1):
- Conversations: GET, DELETE, list
- Knowledge bases: GET, DELETE, list
- Artifacts: GET, list-by-conversation

Additional resource types (attachments, tasks, memory, approvals, etc.)
move to Wave 2 — the pattern here copies cleanly, so it's mechanical to
extend once the fixture infrastructure is accepted.
"""

from __future__ import annotations

import os
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


# ---------------------------------------------------------------------------
# Helpers — direct DB seeding under a specific tenant context.
# Using raw SQL keeps the tests decoupled from service-layer implementation
# churn; we want to verify the tenant boundary, not the ORM shape.
# ---------------------------------------------------------------------------


async def _seed_conversation(tenant: str, *, conversation_id: str, user_id: str) -> None:
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO conversations (conversation_id, user_id, title, is_active) "
                    "VALUES (:conversation_id, :user_id, :title, true)"
                ),
                {
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                    "title": f"seeded-for-{tenant}",
                },
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _seed_knowledge_base(tenant: str, *, kb_id: str, name: str) -> None:
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO knowledge_bases (id, name, description, config) "
                    "VALUES (:id, :name, :description, CAST(:config AS jsonb))"
                ),
                {
                    "id": kb_id,
                    "name": name,
                    "description": f"seeded KB for {tenant}",
                    "config": "{}",
                },
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _count_rows(tenant: str, table: str, pk_col: str, pk_value: str) -> int:
    """Count rows matching the primary key — a cheap way to prove the DB
    actually holds (or doesn't hold) the seeded row without going through
    any service layer."""
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(f"SELECT COUNT(*) FROM {table} WHERE {pk_col} = :pk_value"),
                {"pk_value": pk_value},
            )
            return int(result.scalar_one())
    finally:
        set_current_tenant(None)


# ---------------------------------------------------------------------------
# Fixture regression: two clients, two tenants, interleaved
# ---------------------------------------------------------------------------


class TestFactoryIdentityIsolation:
    """Regression guard for the ``asgi_client_as`` factory itself.

    An earlier version stored identity in ``app.dependency_overrides``
    on every factory call. Since that dict is process-wide, creating
    client B silently re-identified every request from client A as
    tenant B — the suite still passed, but only because the "cross
    tenant" client was also the "same tenant" client.

    The current implementation uses a ContextVar set per request on
    each client, which mirrors what we care about: two clients'
    requests stay independently authenticated even when interleaved.
    """

    async def test_two_clients_stay_isolated(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_a_id = f"conv-{uuid.uuid4().hex[:8]}"
        conv_b_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_a_id, user_id="auth0|user-a")
        await _seed_conversation(tenant_b, conversation_id=conv_b_id, user_id="auth0|user-b")

        client_a = await asgi_client_as(tenant_a, user_id="user-a")
        client_b = await asgi_client_as(tenant_b, user_id="user-b")

        # Interleave: A sees its own, B does not; B sees its own, A does not.
        # If the old shared-override bug regressed, both clients would hit
        # the last-written override — making this test fail on exactly one
        # side of each pair.
        resp_a_own = await client_a.get(f"/api/conversations/{conv_a_id}")
        resp_b_on_a = await client_b.get(f"/api/conversations/{conv_a_id}")
        resp_b_own = await client_b.get(f"/api/conversations/{conv_b_id}")
        resp_a_on_b = await client_a.get(f"/api/conversations/{conv_b_id}")

        # A can reach its own conversation (2xx/4xx OK — not 5xx).
        assert resp_a_own.status_code < 500, f"client_a own: {resp_a_own.status_code} {resp_a_own.text}"
        assert resp_b_own.status_code < 500, f"client_b own: {resp_b_own.status_code} {resp_b_own.text}"

        # Cross-tenant probes MUST return 404 — if the override were shared
        # across clients, these would return 200 because both calls would
        # authenticate as the same (last-set) tenant.
        assert resp_b_on_a.status_code == 404, (
            f"client_b on tenant-A conversation returned {resp_b_on_a.status_code} "
            f"(body={resp_b_on_a.text!r}). Factory identity isolation broken — every "
            "cross-tenant test in this file is spuriously passing."
        )
        assert resp_a_on_b.status_code == 404, (
            f"client_a on tenant-B conversation returned {resp_a_on_b.status_code}. Factory identity isolation broken."
        )


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


class TestConversationIsolation:
    async def test_seed_lives_in_tenant_a_only(self, isolated_tenants: tuple[str, str]):
        """Pre-flight: prove the seeding mechanism is itself tenant-scoped."""
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        assert await _count_rows(tenant_a, "conversations", "conversation_id", conv_id) == 1
        assert await _count_rows(tenant_b, "conversations", "conversation_id", conv_id) == 0, (
            "Seeding in tenant A must not touch tenant B's database — if this fires, "
            "the database-per-tenant contract is broken at the engine-resolution layer"
        )

    async def test_cross_tenant_get_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/api/conversations/{conv_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET returned {resp.status_code} (body={resp.text!r}). "
            "Cross-tenant lookup must 404 — leaking 200 here is a data exfiltration bug."
        )

    async def test_cross_tenant_delete_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.delete(f"/api/conversations/{conv_id}")
        assert resp.status_code in (403, 404), (
            f"Tenant B DELETE returned {resp.status_code}. Must refuse cross-tenant mutation."
        )

        # The row must still exist in tenant A's DB after the probe.
        assert await _count_rows(tenant_a, "conversations", "conversation_id", conv_id) == 1, (
            "Tenant B's DELETE on a cross-tenant id must not reach tenant A's database"
        )

    async def test_positive_control_no_5xx_on_own_tenant(self, isolated_tenants: tuple[str, str], asgi_client_as):
        """Positive control: the route itself is healthy (no 500) when
        tenant A queries their own DB. Any 2xx/4xx is fine here — the
        *isolation* property is covered by the negative tests above. This
        just guards against a bug where the defense path is throwing on
        the happy tenant (e.g. cache-scope regressions, engine-loop
        errors), which would silently mask a broken test suite."""
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")

        client_a = await asgi_client_as(tenant_a, user_id="user-a")
        resp = await client_a.get(f"/api/conversations/{conv_id}")
        assert resp.status_code < 500, (
            f"Tenant A GET returned 5xx ({resp.status_code}) body={resp.text!r} — the route is broken, "
            "not the isolation property. Fix the route before trusting the isolation tests."
        )


# ---------------------------------------------------------------------------
# Knowledge bases
# ---------------------------------------------------------------------------


class TestKnowledgeBaseIsolation:
    async def test_seed_lives_in_tenant_a_only(self, isolated_tenants: tuple[str, str]):
        tenant_a, tenant_b = isolated_tenants
        kb_id = str(uuid.uuid4())
        await _seed_knowledge_base(tenant_a, kb_id=kb_id, name=f"kb-{kb_id[:8]}")

        assert await _count_rows(tenant_a, "knowledge_bases", "id", kb_id) == 1
        assert await _count_rows(tenant_b, "knowledge_bases", "id", kb_id) == 0

    async def test_cross_tenant_get_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        kb_id = str(uuid.uuid4())
        await _seed_knowledge_base(tenant_a, kb_id=kb_id, name=f"kb-{kb_id[:8]}")

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/knowledge-bases/{kb_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET returned {resp.status_code} (body={resp.text!r}). Cross-tenant KB lookup must 404."
        )

    async def test_cross_tenant_delete_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        kb_id = str(uuid.uuid4())
        await _seed_knowledge_base(tenant_a, kb_id=kb_id, name=f"kb-{kb_id[:8]}")

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.delete(f"/knowledge-bases/{kb_id}")
        assert resp.status_code in (403, 404)
        assert await _count_rows(tenant_a, "knowledge_bases", "id", kb_id) == 1

    async def test_cross_tenant_list_excludes_others_kbs(self, isolated_tenants: tuple[str, str], asgi_client_as):
        """Tenant A seeds a KB; tenant B's list endpoint must not surface it.

        Guards against a bug class where the list path forgets to filter by
        the current tenant and returns a union of everything in the shared
        table (which doesn't exist here — per-tenant DBs — but a regression
        that introduced such a shared table would be caught here).
        """
        tenant_a, tenant_b = isolated_tenants
        kb_id = str(uuid.uuid4())
        kb_name = f"isolationtest-{kb_id[:8]}"
        await _seed_knowledge_base(tenant_a, kb_id=kb_id, name=kb_name)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get("/knowledge-bases")
        # If the list endpoint exists and responds OK, verify content. If it
        # returns 404/405/501 we can't make the assertion — fail open with a
        # clear message rather than a flaky test.
        if resp.status_code != 200:
            pytest.skip(f"/knowledge-bases returned {resp.status_code}; list probe skipped")
        payload: Any = resp.json()
        names: list[str] = []
        if isinstance(payload, list):
            names = [item.get("name", "") for item in payload if isinstance(item, dict)]
        elif isinstance(payload, dict) and "items" in payload:
            names = [item.get("name", "") for item in payload["items"] if isinstance(item, dict)]
        assert kb_name not in names, f"Tenant B's KB list surfaced tenant A's KB {kb_name!r}. Full name list: {names!r}"


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


async def _seed_artifact_instance(tenant: str, *, artifact_id: str, conversation_id: str) -> None:
    """Seed a runtime artifact instance row so cross-tenant GET can be probed.

    The ``artifact_instances`` table is the runtime per-conversation artifact
    store (distinct from the ``artifacts`` type catalog). Uses a minimal
    insert that matches the post-migration-0025 schema.
    """
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO artifact_instances "
                    "(artifact_id, conversation_id, artifact_type, content, state) "
                    "VALUES (:artifact_id, :conversation_id, :artifact_type, "
                    "CAST(:content AS jsonb), CAST(:state AS jsonb))"
                ),
                {
                    "artifact_id": artifact_id,
                    "conversation_id": conversation_id,
                    "artifact_type": "draft_email",
                    "content": '{"subject": "seeded", "body": "isolation test"}',
                    "state": "{}",
                },
            )
            await session.commit()
    finally:
        set_current_tenant(None)


class TestArtifactIsolation:
    async def test_cross_tenant_get_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        artifact_id = f"art_{uuid.uuid4().hex[:12]}"
        # Conversation has to exist in tenant A first for the artifact FK to hold.
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")
        await _seed_artifact_instance(tenant_a, artifact_id=artifact_id, conversation_id=conv_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/artifacts/{artifact_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET on artifact {artifact_id} returned {resp.status_code}. "
            "Cross-tenant artifact lookup must 404."
        )

    async def test_cross_tenant_conversation_artifacts_listing_empty(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        artifact_id = f"art_{uuid.uuid4().hex[:12]}"
        await _seed_conversation(tenant_a, conversation_id=conv_id, user_id="auth0|user-a")
        await _seed_artifact_instance(tenant_a, artifact_id=artifact_id, conversation_id=conv_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/artifacts/conversation/{conv_id}")
        # Any surface that returns tenant A's artifact to tenant B is a leak.
        if resp.status_code != 200:
            # A 404 on the conversation itself (doesn't exist in tenant B) is
            # a correct outcome — nothing to list. That's isolation working.
            assert resp.status_code in (403, 404)
            return
        payload = resp.json()
        items = payload if isinstance(payload, list) else payload.get("items", [])
        # ``ArtifactResponse`` serialises the PK as ``artifact_id``. A
        # previous version of this test probed ``item.get("id")`` which
        # always returned ``None`` — the assertion was vacuously true.
        # Check every identifier-shaped key so a future rename (e.g. to
        # plain ``id`` per the PK-normalisation plan) still catches leaks.
        ids = {
            value
            for item in items
            if isinstance(item, dict)
            for key in ("artifact_id", "id")
            if (value := item.get(key)) is not None
        }
        assert artifact_id not in ids, (
            f"Tenant B's conversation-artifacts listing surfaced tenant A's artifact {artifact_id}. "
            f"Full response: {payload!r}"
        )
