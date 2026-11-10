"""Multi-tenant isolation tests — the prod-readiness gate for W1.5 and W2.5.

Exercises the isolation property end-to-end: tenant A seeds a resource
directly into tenant A's Postgres database (bypassing any creation-flow
complexity), then tenant B authenticates and probes the same resource id
via the REST API. Every probe must return 404 — tenant B's database has
no such row, and the database-per-tenant contract guarantees the lookup
can't reach tenant A's data.

Tests skipped when ``DATABASE_URL`` is unset (see ``conftest.py``).

Scope of the first cut (W1.5, Wave 1):
- Conversations: GET, DELETE, list
- Knowledge bases: GET, DELETE, list
- Artifacts: GET, list-by-conversation

Scope of the extension (W2.5, Wave 2):
- Attachments: GET, DELETE, list
- User settings: GET, PATCH, reset
- Prompt configs: GET, PUT, DELETE
- Access control (conversation user scoping): within-tenant per-user
  access enforcement via ``require_conversation_access``.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from tests.fixtures.principals import canonical_test_user_id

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
    grant_id = "cg_" + hashlib.sha256(f"{conversation_id}:owner:{user_id}".encode()).hexdigest()[:32]
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO conversations (id, owner_user_id, title, is_active) "
                    "VALUES (:id, :user_id, :title, true)"
                ),
                {
                    "id": conversation_id,
                    "user_id": user_id,
                    "title": f"seeded-for-{tenant}",
                },
            )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO conversation_grants (
                        id, conversation_id, grantee_type, grantee_id,
                        access_level, grant_source, granted_by_user_id
                    )
                    VALUES (:grant_id, :conversation_id, 'user', :user_id, 'owner', 'owner', :user_id)
                    """
                ),
                {"grant_id": grant_id, "conversation_id": conversation_id, "user_id": user_id},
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
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_a_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )
        await _seed_conversation(
            tenant_b,
            conversation_id=conv_b_id,
            user_id=canonical_test_user_id("auth0|user-b"),
        )

        client_a = await asgi_client_as(tenant_a, user_id="user-a")
        client_b = await asgi_client_as(tenant_b, user_id="user-b")

        # Interleave: A sees its own, B does not; B sees its own, A does not.
        # If the old shared-override bug regressed, both clients would hit
        # the last-written override — making this test fail on exactly one
        # side of each pair.
        resp_a_own = await client_a.get(f"/api/v1/conversations/{conv_a_id}")
        resp_b_on_a = await client_b.get(f"/api/v1/conversations/{conv_a_id}")
        resp_b_own = await client_b.get(f"/api/v1/conversations/{conv_b_id}")
        resp_a_on_b = await client_a.get(f"/api/v1/conversations/{conv_b_id}")

        # Both owners must receive the conversation they seeded, not merely a
        # non-5xx response that could still be an authorization failure.
        assert resp_a_own.status_code == 200, f"client_a own: {resp_a_own.status_code} {resp_a_own.text}"
        assert resp_b_own.status_code == 200, f"client_b own: {resp_b_own.status_code} {resp_b_own.text}"
        assert resp_a_own.json()["id"] == conv_a_id
        assert resp_b_own.json()["id"] == conv_b_id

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
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )

        assert await _count_rows(tenant_a, "conversations", "id", conv_id) == 1
        assert await _count_rows(tenant_b, "conversations", "id", conv_id) == 0, (
            "Seeding in tenant A must not touch tenant B's database — if this fires, "
            "the database-per-tenant contract is broken at the engine-resolution layer"
        )

    async def test_cross_tenant_get_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/api/v1/conversations/{conv_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET returned {resp.status_code} (body={resp.text!r}). "
            "Cross-tenant lookup must 404 — leaking 200 here is a data exfiltration bug."
        )

    async def test_cross_tenant_delete_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.delete(f"/api/v1/conversations/{conv_id}")
        assert resp.status_code in (403, 404), (
            f"Tenant B DELETE returned {resp.status_code}. Must refuse cross-tenant mutation."
        )

        # The row must still exist in tenant A's DB after the probe.
        assert await _count_rows(tenant_a, "conversations", "id", conv_id) == 1, (
            "Tenant B's DELETE on a cross-tenant id must not reach tenant A's database"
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
        resp = await client_b.get(f"/api/v1/knowledge-bases/{kb_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET returned {resp.status_code} (body={resp.text!r}). Cross-tenant KB lookup must 404."
        )

    async def test_cross_tenant_delete_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        kb_id = str(uuid.uuid4())
        await _seed_knowledge_base(tenant_a, kb_id=kb_id, name=f"kb-{kb_id[:8]}")

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.delete(f"/api/v1/knowledge-bases/{kb_id}")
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
        resp = await client_b.get("/api/v1/knowledge-bases")
        assert resp.status_code == 200, (
            f"Tenant-isolation list contract requires /api/v1/knowledge-bases; got {resp.status_code}: {resp.text}"
        )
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
                    "(id, conversation_id, artifact_type, content, state) "
                    "VALUES (:id, :conversation_id, :artifact_type, "
                    "CAST(:content AS jsonb), CAST(:state AS jsonb))"
                ),
                {
                    "id": artifact_id,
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
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )
        await _seed_artifact_instance(tenant_a, artifact_id=artifact_id, conversation_id=conv_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/api/v1/artifacts/{artifact_id}")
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
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a"),
        )
        await _seed_artifact_instance(tenant_a, artifact_id=artifact_id, conversation_id=conv_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/api/v1/conversations/{conv_id}/artifacts")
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


# ---------------------------------------------------------------------------
# Attachments (W2.5)
# ---------------------------------------------------------------------------


async def _seed_attachment(
    tenant: str,
    *,
    attachment_id: str,
    conversation_id: str | None = None,
    agent_id: str = "universal",
    filename: str = "seeded.txt",
) -> None:
    """Seed a minimal attachment row directly into the tenant DB.

    The per-agent ``/agents/{id}/attachments/{file_id}`` endpoint enforces
    an agent-ownership check after the metadata lookup, so the cross-tenant
    probe only exercises isolation if the lookup itself respects the
    current tenant. Using the universal agent id keeps that extra check
    out of the way — the 404 must come from "row not in tenant B's DB",
    not from "wrong agent_id".
    """
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO attachments "
                    "(id, conversation_id, filename, file_type, file_size, file_path, extra_metadata) "
                    "VALUES (:id, :conversation_id, :filename, :file_type, :file_size, :file_path, "
                    "CAST(:extra_metadata AS json))"
                ),
                {
                    "id": attachment_id,
                    "conversation_id": conversation_id,
                    "filename": filename,
                    "file_type": ".txt",
                    "file_size": 12,
                    "file_path": f"/tmp/seed-{attachment_id}.txt",
                    "extra_metadata": f'{{"agent_id": "{agent_id}", "summary": "seeded for {tenant}"}}',
                },
            )
            await session.commit()
    finally:
        set_current_tenant(None)


class TestAttachmentIsolation:
    """Attachment cross-tenant isolation.

    The universal attachment router (``/api/attachments/{file_id}``) is the
    cleanest probe target: agent-scoped paths layer an additional ownership
    check on top of the DB lookup, which would mask the isolation property
    we actually want to verify.
    """

    async def test_seed_lives_in_tenant_a_only(self, isolated_tenants: tuple[str, str]):
        tenant_a, tenant_b = isolated_tenants
        attachment_id = str(uuid.uuid4())
        await _seed_attachment(tenant_a, attachment_id=attachment_id)

        assert await _count_rows(tenant_a, "attachments", "id", attachment_id) == 1
        assert await _count_rows(tenant_b, "attachments", "id", attachment_id) == 0, (
            "Seeding in tenant A must not touch tenant B's attachments table"
        )

    async def test_cross_tenant_get_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        attachment_id = str(uuid.uuid4())
        await _seed_attachment(tenant_a, attachment_id=attachment_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        # Probe the universal router — the S3 fetch happens after the DB
        # metadata lookup, so a row miss short-circuits before touching S3.
        resp = await client_b.get(f"/api/v1/attachments/{attachment_id}")
        assert resp.status_code == 404, (
            f"Tenant B GET on attachment {attachment_id} returned {resp.status_code} "
            f"(body={resp.text!r}). Cross-tenant attachment lookup must 404."
        )

    async def test_cross_tenant_delete_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, tenant_b = isolated_tenants
        attachment_id = str(uuid.uuid4())
        await _seed_attachment(tenant_a, attachment_id=attachment_id)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.delete(f"/api/v1/attachments/{attachment_id}")
        assert resp.status_code in (403, 404), (
            f"Tenant B DELETE on attachment {attachment_id} returned {resp.status_code}. "
            "Must refuse cross-tenant mutation."
        )
        assert await _count_rows(tenant_a, "attachments", "id", attachment_id) == 1, (
            "Tenant B's DELETE on a cross-tenant attachment id must not reach tenant A's row"
        )

    async def test_cross_tenant_list_excludes_others_attachments(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        """Tenant A seeds an attachment; tenant B's list must not surface it."""
        tenant_a, tenant_b = isolated_tenants
        attachment_id = str(uuid.uuid4())
        filename = f"isolationtest-{attachment_id}.txt"
        await _seed_attachment(tenant_a, attachment_id=attachment_id, filename=filename)

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get("/api/v1/attachments")
        assert resp.status_code == 200, (
            f"Tenant-isolation list contract requires /api/v1/attachments; got {resp.status_code}: {resp.text}"
        )
        payload: Any = resp.json()
        items = payload.get("attachments", []) if isinstance(payload, dict) else payload
        ids = {
            value
            for item in items
            if isinstance(item, dict)
            for key in ("file_id", "id")
            if (value := item.get(key)) is not None
        }
        names = {item.get("original_name") for item in items if isinstance(item, dict)}
        assert attachment_id not in ids and filename not in names, (
            f"Tenant B's attachments list surfaced tenant A's attachment {attachment_id!r} "
            f"(filename {filename!r}). Full response: {payload!r}"
        )


# ---------------------------------------------------------------------------
# Settings (W2.5)
# ---------------------------------------------------------------------------


async def _seed_user_settings(tenant: str, *, user_id: str, settings_json: str) -> None:
    """Seed a ``user_settings`` row for a canonical principal ID."""
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("INSERT INTO user_settings (user_id, settings) VALUES (:user_id, CAST(:settings AS jsonb))"),
                {"user_id": user_id, "settings": settings_json},
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _read_about_user(tenant: str, user_id: str) -> str | None:
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            return await session.scalar(
                sa.text(
                    "SELECT settings #>> '{personalization,aboutUser}' FROM user_settings WHERE user_id = :user_id"
                ),
                {"user_id": user_id},
            )
    finally:
        set_current_tenant(None)


class TestSettingsIsolation:
    """User settings stay isolated when the same principal belongs to two tenants."""

    async def test_seed_lives_in_tenant_a_only(self, isolated_tenants: tuple[str, str]):
        tenant_a, tenant_b = isolated_tenants
        user_id = canonical_test_user_id(f"auth0|user-shared-{uuid.uuid4().hex[:6]}")
        await _seed_user_settings(
            tenant_a,
            user_id=user_id,
            settings_json='{"personalization": {"aboutUser": "TENANT_A_SECRET_MARKER"}}',
        )

        assert await _count_rows(tenant_a, "user_settings", "user_id", user_id) == 1
        assert await _count_rows(tenant_b, "user_settings", "user_id", user_id) == 0, (
            "Seeding in tenant A must not touch tenant B's user_settings table"
        )

    async def test_cross_tenant_get_returns_defaults_not_other_tenants_override(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        tenant_a, tenant_b = isolated_tenants
        # Use the same principal id in both tenants so the only thing
        # that differs between the two reads is the tenant boundary.
        user_id = f"shared-{uuid.uuid4().hex[:6]}"
        principal_id = canonical_test_user_id(f"auth0|{user_id}")
        marker = f"TENANT_A_ONLY_{uuid.uuid4().hex[:8]}"
        await _seed_user_settings(
            tenant_a,
            user_id=principal_id,
            settings_json=f'{{"personalization": {{"aboutUser": "{marker}"}}}}',
        )

        client_b = await asgi_client_as(tenant_b, user_id=user_id)
        resp = await client_b.get("/api/v1/settings")
        assert resp.status_code == 200, (
            f"Tenant B GET /settings returned {resp.status_code} (body={resp.text!r}); "
            "the defaults-merge path must work for the happy case so the isolation assertion is meaningful"
        )
        assert resp.json()["settings"]["personalization"]["aboutUser"] == ""

    async def test_cross_tenant_update_does_not_touch_other_tenants_row(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        """Tenant B's PATCH must write into tenant B's DB, not tenant A's."""
        tenant_a, tenant_b = isolated_tenants
        user_id = f"shared-{uuid.uuid4().hex[:6]}"
        principal_id = canonical_test_user_id(f"auth0|{user_id}")
        tenant_a_marker = f"TENANT_A_UNCHANGED_{uuid.uuid4().hex[:8]}"
        await _seed_user_settings(
            tenant_a,
            user_id=principal_id,
            settings_json=f'{{"personalization": {{"aboutUser": "{tenant_a_marker}"}}}}',
        )

        client_b = await asgi_client_as(tenant_b, user_id=user_id)
        tenant_b_value = "TENANT_B_WROTE_THIS"
        resp = await client_b.patch(
            "/api/v1/settings",
            json={"settings": {"personalization": {"aboutUser": tenant_b_value}}},
        )
        assert resp.status_code == 200, f"Tenant B PATCH /settings failed ({resp.status_code}) body={resp.text!r}"
        assert resp.json()["settings"]["personalization"]["aboutUser"] == tenant_b_value
        assert await _read_about_user(tenant_b, principal_id) == tenant_b_value
        assert await _read_about_user(tenant_a, principal_id) == tenant_a_marker

    async def test_reset_in_one_tenant_does_not_clear_other_tenants_row(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        """Tenant B's /settings/reset must be tenant-local."""
        tenant_a, tenant_b = isolated_tenants
        user_id = f"shared-{uuid.uuid4().hex[:6]}"
        principal_id = canonical_test_user_id(f"auth0|{user_id}")
        tenant_a_marker = f"TENANT_A_SURVIVES_{uuid.uuid4().hex[:8]}"
        await _seed_user_settings(
            tenant_a,
            user_id=principal_id,
            settings_json=f'{{"personalization": {{"aboutUser": "{tenant_a_marker}"}}}}',
        )
        await _seed_user_settings(
            tenant_b,
            user_id=principal_id,
            settings_json='{"personalization": {"aboutUser": "TENANT_B_RESET_ME"}}',
        )

        client_b = await asgi_client_as(tenant_b, user_id=user_id)
        resp = await client_b.post("/api/v1/settings/reset")
        assert resp.status_code == 200, f"Tenant B POST /settings/reset failed ({resp.status_code}) body={resp.text!r}"
        assert resp.json()["settings"]["personalization"]["aboutUser"] == ""

        assert await _read_about_user(tenant_b, principal_id) is None
        assert await _read_about_user(tenant_a, principal_id) == tenant_a_marker, (
            "Tenant B's /settings/reset cleared tenant A's row. Reset crossed the tenant boundary."
        )


# ---------------------------------------------------------------------------
# Prompt configs (W2.5)
# ---------------------------------------------------------------------------


async def _seed_user_agent(tenant: str, *, agent_id: str, name: str) -> None:
    """Seed a minimal ``agents`` row so prompt_configs FKs resolve.

    The isolation fixture runs ``bootstrap_tenant`` with an empty agent
    registry (tests don't import ``agents/__init__.py``), so the tenant's
    agents table is empty. Seed a user-type agent directly — the factory
    creates these without requiring a Python implementation class,
    which keeps the test independent of the system-agent import graph.
    """
    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("INSERT INTO agents (id, name, is_system_agent, is_active) VALUES (:id, :name, false, true)"),
                {"id": agent_id, "name": name},
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _seed_prompt_config(
    tenant: str,
    *,
    agent_id: str,
    user_id: str | None,
    custom_instructions: str | None,
    block_ids: list[str] | None = None,
) -> None:
    """Seed a ``prompt_configs`` row in the given tenant.

    ``user_id=None`` represents the tenant-default config; a string id
    represents a per-user override. Both are valid in the schema.
    """
    import json

    set_current_tenant(tenant)
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO prompt_configs "
                    "(agent_id, user_id, block_ids, custom_instructions) "
                    "VALUES ("
                    ":agent_id, :user_id, CAST(:block_ids AS jsonb), :custom_instructions"
                    ")"
                ),
                {
                    "agent_id": agent_id,
                    "user_id": user_id,
                    "block_ids": json.dumps(block_ids or []),
                    "custom_instructions": custom_instructions,
                },
            )
            await session.commit()
    finally:
        set_current_tenant(None)


async def _seed_test_agents_in_both(
    tenants: tuple[str, str],
) -> str:
    """Seed matching user-type agents in both tenants under the *same* agent id.

    Using the same agent id string in both tenants lets the cross-tenant
    probe pass the agent-existence gate in tenant B (``get_agent_by_id``
    resolves) while the prompt_config row only exists in tenant A. A
    leak manifests as tenant B's endpoint returning tenant A's value;
    correct behavior returns tenant B's persisted snapshot.

    With distinct ids, tenant B's lookup keys would never collide with
    tenant A's seeded row and the assertions pass vacuously even if
    tenant-scoping broke — exactly the bug Cursor Bugbot flagged on
    PR #334.
    """
    tenant_a, tenant_b = tenants
    shared_agent_id = f"agent-{uuid.uuid4().hex[:10]}"
    await _seed_user_agent(tenant_a, agent_id=shared_agent_id, name=f"test-agent-{shared_agent_id[-6:]}")
    await _seed_user_agent(tenant_b, agent_id=shared_agent_id, name=f"test-agent-{shared_agent_id[-6:]}")
    return shared_agent_id


class TestPromptConfigIsolation:
    """Prompt-config cross-tenant isolation.

    ``prompt_configs.agent_id`` FKs to the per-tenant ``agents.id``. Each
    test seeds a disposable user-type agent in both tenants (with
    the same id so the tenant boundary is the only discriminator), then
    puts a prompt_config row against tenant A's agent and verifies
    tenant B's endpoint can't see or modify it.
    """

    @pytest.fixture(autouse=True)
    def _grant_tenant_admin(self, monkeypatch):
        """Treat the probing users as tenant admins.

        The prompt-config endpoints are admin-gated; without this the
        probes stop at the 403 guard and never reach the tenant-scoped
        read/write paths these tests exist to exercise.
        """

        async def _allow(_principal, *, detail):
            del detail

        monkeypatch.setattr("app.endpoints.prompts.require_tenant_admin_principal", _allow)

    async def test_seed_lives_in_tenant_a_only(self, isolated_tenants: tuple[str, str]):
        tenant_a, tenant_b = isolated_tenants
        agent_id = await _seed_test_agents_in_both(isolated_tenants)
        await _seed_prompt_config(
            tenant_a,
            agent_id=agent_id,
            user_id=None,
            custom_instructions="TENANT_A_ONLY_PROMPT_CONFIG",
        )

        assert await _count_rows(tenant_a, "prompt_configs", "agent_id", agent_id) == 1
        assert await _count_rows(tenant_b, "prompt_configs", "agent_id", agent_id) == 0

    async def test_cross_tenant_get_returns_tenant_b_snapshot_not_tenant_a_override(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        """Tenant B's GET on its own agent must not see tenant A's custom_instructions."""
        tenant_a, tenant_b = isolated_tenants
        marker = f"TENANT_A_PROMPT_MARKER_{uuid.uuid4().hex[:8]}"
        agent_id = await _seed_test_agents_in_both(isolated_tenants)
        await _seed_prompt_config(
            tenant_a,
            agent_id=agent_id,
            user_id=None,  # Tenant-default config (highest-precedence fallback)
            custom_instructions=marker,
        )
        await _seed_prompt_config(
            tenant_b,
            agent_id=agent_id,
            user_id=None,
            custom_instructions=None,
        )

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        resp = await client_b.get(f"/api/v1/agents/{agent_id}/prompts/config")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert (payload.get("custom_instructions") or "") != marker, (
            f"Tenant B's prompt-config GET leaked tenant A's custom_instructions {marker!r}. Full payload: {payload!r}"
        )

    async def test_cross_tenant_put_does_not_touch_other_tenants_row(
        self, isolated_tenants: tuple[str, str], asgi_client_as, monkeypatch
    ):
        """Tenant B's PUT on its agent prompt config must not write into tenant A's DB.

        The endpoint persists via the current tenant's DB engine; a broken
        tenant-scope resolution would silently upsert into the wrong DB.
        """
        tenant_a, tenant_b = isolated_tenants
        tenant_a_marker = f"TENANT_A_SURVIVES_{uuid.uuid4().hex[:8]}"
        agent_id = await _seed_test_agents_in_both(isolated_tenants)
        await _seed_prompt_config(
            tenant_a,
            agent_id=agent_id,
            user_id=None,
            custom_instructions=tenant_a_marker,
        )
        await _seed_prompt_config(
            tenant_b,
            agent_id=agent_id,
            user_id=None,
            custom_instructions=None,
        )

        async def forbidden_runtime(*_args, **_kwargs):
            raise AssertionError("Prompt settings writes must not build an execution graph")

        monkeypatch.setattr("framework.agents.agent_factory.AgentFactory.create_from_db", forbidden_runtime)
        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        blocks_resp = await client_b.get(f"/api/v1/agents/{agent_id}/prompts/blocks")
        assert blocks_resp.status_code == 200, (
            f"Tenant B blocks GET returned {blocks_resp.status_code}; the PUT probe needs the live "
            f"catalog revision to exercise an authorized write. body={blocks_resp.text!r}"
        )
        config_resp = await client_b.get(f"/api/v1/agents/{agent_id}/prompts/config")
        assert config_resp.status_code == 200, config_resp.text
        resp = await client_b.put(
            f"/api/v1/agents/{agent_id}/prompts/config",
            json={
                "block_ids": [],
                "expected_revision": config_resp.json()["revision"],
                "expected_catalog_revision": blocks_resp.json()["catalog_revision"],
            },
        )
        assert resp.status_code == 200, (
            f"Tenant B PUT must succeed against its own tenant so the probe exercises a real write "
            f"({resp.status_code}) body={resp.text!r}"
        )

        assert resp.json()["revision"] == config_resp.json()["revision"] + 1
        saved_b = await client_b.get(f"/api/v1/agents/{agent_id}/prompts/config")
        assert saved_b.status_code == 200, saved_b.text
        assert saved_b.json()["revision"] == resp.json()["revision"]
        assert saved_b.json()["block_ids"] == []

        set_current_tenant(tenant_a)
        try:
            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.text(
                        "SELECT custom_instructions FROM prompt_configs WHERE agent_id = :agent_id AND user_id IS NULL"
                    ),
                    {"agent_id": agent_id},
                )
                row = result.first()
        finally:
            set_current_tenant(None)
        assert row is not None, "Tenant A's seeded prompt_configs row disappeared after tenant B's PUT"
        assert row.custom_instructions == tenant_a_marker, (
            f"Tenant A's prompt_configs.custom_instructions changed from {tenant_a_marker!r} "
            f"to {row.custom_instructions!r}. Write crossed the tenant boundary."
        )

    async def test_cross_tenant_delete_does_not_touch_other_tenants_row(
        self, isolated_tenants: tuple[str, str], asgi_client_as
    ):
        """Tenant B's DELETE for their own agent must not delete tenant A's seeded config."""
        tenant_a, tenant_b = isolated_tenants
        agent_id = await _seed_test_agents_in_both(isolated_tenants)
        await _seed_prompt_config(
            tenant_a,
            agent_id=agent_id,
            user_id="auth0|user-b",
            custom_instructions="TENANT_A_SHOULD_SURVIVE",
        )
        await _seed_prompt_config(
            tenant_b,
            agent_id=agent_id,
            user_id=None,
            custom_instructions=None,
        )

        client_b = await asgi_client_as(tenant_b, user_id="user-b")
        config_resp = await client_b.get(f"/api/v1/agents/{agent_id}/prompts/config")
        assert config_resp.status_code == 200, config_resp.text
        resp = await client_b.delete(
            f"/api/v1/agents/{agent_id}/prompts/config",
            params={"expected_revision": config_resp.json()["revision"]},
        )
        assert resp.status_code < 500, f"Tenant B DELETE returned 5xx ({resp.status_code}) body={resp.text!r}"

        # Tenant A's row must still exist.
        assert await _count_rows(tenant_a, "prompt_configs", "agent_id", agent_id) == 1, (
            "Tenant B's DELETE deleted tenant A's prompt_configs row. Delete crossed the tenant boundary."
        )


# ---------------------------------------------------------------------------
# Access control (W2.5)
# ---------------------------------------------------------------------------
#
# This codebase does not have an explicit ``agent_users`` table — the primary
# access-control surface is the per-tenant database boundary itself (which
# W1.5 + the cross-tenant tests above exercise). The one layer of in-tenant
# per-user access control is ``require_conversation_access``, which scopes
# conversation reads/writes to the owning auth0 user id.
#
# These tests verify that within a single tenant, user A cannot read user
# B's conversations. A failure here would constitute a same-tenant privilege
# escalation — the sibling bug class to cross-tenant leakage.


class TestConversationAccessControl:
    """Within-tenant per-user access control on conversations.

    ``require_conversation_access(conv_id, user_id)`` is the only
    non-tenant-boundary access gate in the codebase. Test that user
    A's conversation is invisible to user B inside the same tenant,
    via GET, DELETE, and list.
    """

    async def test_cross_user_get_same_tenant_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a1"),
        )

        client_a2 = await asgi_client_as(tenant_a, user_id="user-a2")
        resp = await client_a2.get(f"/api/v1/conversations/{conv_id}")
        assert resp.status_code == 404, (
            f"User-A2 GET on user-A1's conversation {conv_id} returned {resp.status_code} "
            f"(body={resp.text!r}). Same-tenant cross-user read must 404."
        )

    async def test_cross_user_delete_same_tenant_returns_404(self, isolated_tenants: tuple[str, str], asgi_client_as):
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a1"),
        )

        client_a2 = await asgi_client_as(tenant_a, user_id="user-a2")
        resp = await client_a2.delete(f"/api/v1/conversations/{conv_id}")
        assert resp.status_code in (403, 404), (
            f"User-A2 DELETE on user-A1's conversation returned {resp.status_code}. "
            "Must refuse same-tenant cross-user mutation."
        )
        # Row must still exist after the refused delete.
        assert await _count_rows(tenant_a, "conversations", "id", conv_id) == 1, (
            "User-A2's DELETE modified user-A1's row in the same tenant"
        )

    async def test_cross_user_list_same_tenant_excludes_others(self, isolated_tenants: tuple[str, str], asgi_client_as):
        """User-A2's list must not include user-A1's conversations (default user_filter path)."""
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a1"),
        )

        client_a2 = await asgi_client_as(tenant_a, user_id="user-a2")
        resp = await client_a2.get("/api/v1/conversations")
        assert resp.status_code == 200, (
            f"Tenant-isolation list contract requires /api/v1/conversations; got {resp.status_code}: {resp.text}"
        )
        payload: Any = resp.json()
        items = payload.get("conversations", []) if isinstance(payload, dict) else payload
        ids = {
            value
            for item in items
            if isinstance(item, dict)
            for key in ("conversation_id", "id")
            if (value := item.get(key)) is not None
        }
        assert conv_id not in ids, (
            f"User-A2's /api/conversations listing surfaced user-A1's conversation {conv_id}. "
            f"Full response: {payload!r}"
        )

    async def test_owner_can_still_access_own_conversation(self, isolated_tenants: tuple[str, str], asgi_client_as):
        """The owning user receives the conversation they are authorized to read."""
        tenant_a, _ = isolated_tenants
        conv_id = f"conv-{uuid.uuid4().hex[:8]}"
        await _seed_conversation(
            tenant_a,
            conversation_id=conv_id,
            user_id=canonical_test_user_id("auth0|user-a1"),
        )

        client_a1 = await asgi_client_as(tenant_a, user_id="user-a1")
        resp = await client_a1.get(f"/api/v1/conversations/{conv_id}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == conv_id


class TestPersonalContextAccessControl:
    """Memory and Wiki are personal context, not merely tenant data.

    These tests deliberately use two authenticated users in one tenant.  A
    separate database per tenant cannot catch this leak class, so the proof
    must cross the real HTTP -> authenticated principal -> service -> database
    path with both an allowed read and forbidden reads/mutations.
    """

    async def test_memory_cannot_cross_users_in_one_tenant(self, isolated_tenants, asgi_client_as):
        tenant_a, _ = isolated_tenants
        marker = f"USER_A_MEMORY_{uuid.uuid4().hex}"
        owner = await asgi_client_as(tenant_a, user_id="memory-owner")
        stranger = await asgi_client_as(tenant_a, user_id="memory-stranger")

        created = await owner.post(
            "/api/v1/memories",
            json={"content": marker, "kind": "core", "scope": "user"},
        )
        assert created.status_code == 201, created.text
        memory_id = created.json()["id"]

        owner_read = await owner.get(f"/api/v1/memories/{memory_id}")
        stranger_read = await stranger.get(f"/api/v1/memories/{memory_id}")
        stranger_list = await stranger.get("/api/v1/memories?scope=all")
        owner_list = await owner.get("/api/v1/memories?scope=all")
        stranger_delete = await stranger.delete(f"/api/v1/memories/{memory_id}")

        assert owner_read.status_code == 200
        assert owner_read.json()["content"] == marker
        assert stranger_read.status_code == 404
        assert stranger_delete.status_code == 404
        assert stranger_list.status_code == 200
        assert owner_list.status_code == 200
        assert marker not in stranger_list.text
        assert marker in owner_list.text
        assert (await owner.get(f"/api/v1/memories/{memory_id}")).status_code == 200

    async def test_wiki_cannot_cross_users_in_one_tenant(self, isolated_tenants, asgi_client_as):
        tenant_a, _ = isolated_tenants
        marker = f"USER_A_WIKI_{uuid.uuid4().hex}"
        path = f"isolation/{uuid.uuid4().hex}.md"
        owner = await asgi_client_as(tenant_a, user_id="wiki-owner")
        stranger = await asgi_client_as(tenant_a, user_id="wiki-stranger")

        created = await owner.put(
            "/api/v1/wiki/page",
            json={"path": path, "content": marker},
        )
        assert created.status_code == 200, created.text
        expected_updated_at = created.json()["updated_at"]

        owner_read = await owner.get("/api/v1/wiki/page", params={"path": path})
        stranger_read = await stranger.get("/api/v1/wiki/page", params={"path": path})
        stranger_search = await stranger.get("/api/v1/wiki/search", params={"query": marker})
        owner_search = await owner.get("/api/v1/wiki/search", params={"query": marker})
        stranger_delete = await stranger.delete(
            "/api/v1/wiki/page",
            params={"path": path, "expected_updated_at": expected_updated_at},
        )

        assert owner_read.status_code == 200
        assert owner_read.json()["content"] == marker
        assert stranger_read.status_code == 404
        assert stranger_delete.status_code == 404
        assert stranger_search.status_code == 200
        assert owner_search.status_code == 200
        assert marker not in stranger_search.text
        assert marker in owner_search.text
        assert (await owner.get("/api/v1/wiki/page", params={"path": path})).status_code == 200
