"""Real-PostgreSQL proof for atomic opaque runtime-session rotation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

from pydantic import SecretStr
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.base import asyncpg_pgbouncer_connect_args, with_pgbouncer_dialect_args
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    issue_runtime_snapshot_in_session,
    load_runtime_snapshot_in_session,
    revoke_runtime_snapshots_for_scope_in_session,
    runtime_principal_key,
)
from tests.fixtures.prerequisites import require_env
from tests.fixtures.settings import user_settings_fixture

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _database_url() -> str:
    value = require_env("RUNTIME_SESSION_TEST_DATABASE_URL", "runtime session generations run against PostgreSQL")
    return with_pgbouncer_dialect_args(value.replace("postgresql://", "postgresql+asyncpg://", 1))


async def test_rotation_atomically_invalidates_the_previous_snapshot() -> None:
    engine = create_async_engine(
        _database_url(),
        pool_size=2,
        max_overflow=0,
        connect_args=asyncpg_pgbouncer_connect_args(True),
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    family = uuid.uuid4()
    principal_key = runtime_principal_key(
        provider="integration",
        issuer="https://issuer.integration.test",
        subject=f"subject-{uuid.uuid4().hex}",
    )
    context = {
        "runtime": {
            "provider": "integration",
            "tenant": "budget_lab",
            "scopePath": [
                {
                    "provider": "integration",
                    "scopeType": "account",
                    "scopeId": "account-1",
                    "displayName": "Account 1",
                }
            ],
            "effectiveConfig": {},
            "budgetContext": {
                "provider": "default",
                "primarySubject": {
                    "provider": "default",
                    "subjectType": "tenant",
                    "subjectId": "budget_lab",
                },
            },
        }
    }
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    # A snapshot records the identity it was issued to and the policy it was
    # sealed against, so a rotation can be fenced against both.
    snapshot_identity = {
        "tenant_name": "budget_lab",
        "principal_id": f"principal-{uuid.uuid4().hex}",
        "principal_type": "user",
        "provider": "integration",
    }
    snapshot_policy = {
        "canonical_partition_key": "integration:account-1",
        "policy_revision": uuid.uuid4(),
        "policy_digest": "d" * 64,
        "scope_path": context["runtime"]["scopePath"],
        "resource_keys": ["tool:example"],
    }
    try:
        async with sessions() as session, session.begin():
            first = await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=family,
                context_document=context,
                expires_at=expires_at,
                **snapshot_identity,
                **snapshot_policy,
            )
        async with sessions() as session:
            loaded = await load_runtime_snapshot_in_session(
                session,
                snapshot_id=first.snapshot_id,
                principal_key=principal_key,
                session_family=family,
                generation=first.generation,
                context_digest=first.context_digest,
                tenant_name=snapshot_identity["tenant_name"],
                principal_id=snapshot_identity["principal_id"],
                principal_type=snapshot_identity["principal_type"],
                expected_provider=snapshot_identity["provider"],
            )
        assert loaded.context_document == context
        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=first.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=first.generation,
                    context_digest=first.context_digest,
                    tenant_name=snapshot_identity["tenant_name"],
                    principal_id=snapshot_identity["principal_id"],
                    principal_type=snapshot_identity["principal_type"],
                    expected_provider="different-provider",
                )

        async with sessions() as session, session.begin():
            second = await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=family,
                context_document=context,
                expires_at=expires_at,
                **snapshot_identity,
                **snapshot_policy,
            )
        assert second.generation == first.generation + 1

        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=first.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=first.generation,
                    context_digest=first.context_digest,
                    tenant_name=snapshot_identity["tenant_name"],
                    principal_id=snapshot_identity["principal_id"],
                    principal_type=snapshot_identity["principal_type"],
                    expected_provider=snapshot_identity["provider"],
                )
            current = await load_runtime_snapshot_in_session(
                session,
                snapshot_id=second.snapshot_id,
                principal_key=principal_key,
                session_family=family,
                generation=second.generation,
                context_digest=second.context_digest,
                tenant_name=snapshot_identity["tenant_name"],
                principal_id=snapshot_identity["principal_id"],
                principal_type=snapshot_identity["principal_type"],
                expected_provider=snapshot_identity["provider"],
            )
            generation = await session.scalar(
                sa.text(
                    """
                    SELECT generation FROM runtime_session_generations
                    WHERE principal_key = :principal_key AND session_family = :session_family
                    """
                ),
                {"principal_key": principal_key, "session_family": family},
            )
        assert current.generation == 2
        assert generation == 2

        async with sessions() as session, session.begin():
            await revoke_runtime_snapshots_for_scope_in_session(
                session,
                provider="integration",
                scope_type="account",
                scope_id="account-1",
            )
        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=second.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=second.generation,
                    context_digest=second.context_digest,
                    tenant_name=snapshot_identity["tenant_name"],
                    principal_id=snapshot_identity["principal_id"],
                    principal_type=snapshot_identity["principal_type"],
                    expected_provider=snapshot_identity["provider"],
                )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                sa.text(
                    """
                    DELETE FROM runtime_session_generations
                    WHERE principal_key = :principal_key AND session_family = :session_family
                    """
                ),
                {"principal_key": principal_key, "session_family": family},
            )
        await engine.dispose()


@pytest.mark.parametrize("empty_index", [False, True])
async def test_kb_availability_change_revokes_owner_scope_snapshot_in_same_transaction(empty_index: bool) -> None:
    engine = create_async_engine(
        _database_url(),
        pool_size=2,
        max_overflow=0,
        connect_args=asyncpg_pgbouncer_connect_args(True),
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    class _Database:
        async_session_factory = sessions

    kb_id = uuid.uuid4()
    account_id = f"account-{uuid.uuid4().hex}"
    family = uuid.uuid4()
    principal_key = runtime_principal_key(
        provider="integration",
        issuer="https://issuer.integration.test",
        subject=f"availability-{uuid.uuid4().hex}",
    )
    principal_id = f"principal-{uuid.uuid4().hex}"
    scope_path = [
        {
            "provider": "integration",
            "scopeType": "account",
            "scopeId": account_id,
            "displayName": "Availability account",
        }
    ]
    context = {"runtime": {"provider": "integration", "scopePath": scope_path}}
    try:
        async with sessions() as session, session.begin():
            await session.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (
                        id, name, is_public, config, available, published_at, source_index_empty,
                        owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        :id, :name, false, CAST('{}' AS jsonb), true, CASE WHEN :active THEN now() END, :empty,
                        'integration', 'account', :account_id
                    )
                    """
                ),
                {
                    "id": kb_id,
                    "name": f"availability-{kb_id}",
                    "account_id": account_id,
                    "active": not empty_index,
                    "empty": empty_index,
                },
            )
            snapshot = await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=family,
                context_document=context,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                tenant_name="budget_lab",
                principal_id=principal_id,
                principal_type="user",
                provider="integration",
                canonical_partition_key=f"integration:{account_id}",
                policy_revision=uuid.uuid4(),
                policy_digest="a" * 64,
                scope_path=scope_path,
                resource_keys=[f"knowledge_base:{kb_id}"],
            )

        async with sessions() as session:
            loaded = await load_runtime_snapshot_in_session(
                session,
                snapshot_id=snapshot.snapshot_id,
                principal_key=principal_key,
                session_family=family,
                generation=snapshot.generation,
                context_digest=snapshot.context_digest,
                tenant_name="budget_lab",
                principal_id=principal_id,
                principal_type="user",
                expected_provider="integration",
            )
        assert loaded.context_document == context

        updated = await ContentCatalogStore(_Database()).set_db_knowledge_base_available(str(kb_id), False)
        assert updated is not None and updated["available"] is False

        async with sessions() as session:
            with pytest.raises(RuntimeSessionReplayError, match="stale or unavailable"):
                await load_runtime_snapshot_in_session(
                    session,
                    snapshot_id=snapshot.snapshot_id,
                    principal_key=principal_key,
                    session_family=family,
                    generation=snapshot.generation,
                    context_digest=snapshot.context_digest,
                    tenant_name="budget_lab",
                    principal_id=principal_id,
                    principal_type="user",
                    expected_provider="integration",
                )
            assert (
                await session.scalar(sa.text("SELECT available FROM knowledge_bases WHERE id = :id"), {"id": kb_id})
                is False
            )
    finally:
        async with sessions() as session, session.begin():
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": kb_id})
            await session.execute(
                sa.text(
                    """
                    DELETE FROM runtime_session_generations
                    WHERE principal_key = :principal_key AND session_family = :session_family
                    """
                ),
                {"principal_key": principal_key, "session_family": family},
            )
        await engine.dispose()


async def test_machine_session_restores_identity_partition_settings_and_budget(monkeypatch) -> None:
    """Public extension API crosses real config, snapshot, auth, and consumer boundaries."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient
    import jwt
    from starlette.requests import Request

    from agentflow_core.app.asgi import app as asgi_app
    from agentflow_core.app.endpoints import conversation_inspection
    from agentflow_core.app.endpoints.principal_guards import principal_has_scope
    from agentflow_core.app.middleware.auth import (
        principals as auth_principals,
        runtime_session as auth_runtime_session,
        verifiers as auth_verifiers,
    )
    from agentflow_core.config import settings as config_settings
    from agentflow_core.context.tool_context import set_auth_principal
    from agentflow_core.database import connection
    from agentflow_core.database.migration_models import Conversation, ConversationGrant
    from agentflow_core.execution.request_preparation import build_request_context
    from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
    from agentflow_core.execution.scoped_runtime import merge_runtime_effective_settings
    from agentflow_core.extensions import (
        MachineRuntimeSessionRequest,
        PrincipalRef,
        issue_machine_runtime_session,
        runtime_session_service,
    )
    from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
    from agentflow_core.plugins.registry import plugin_registry
    from agentflow_core.scoping import _scoped_storage_common
    from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverrideService
    from agentflow_core.settings import tenant_config_service
    from agentflow_core.streaming.artifact_draft_projection import ArtifactPrivacyContext
    from tests.utils.postgresql_helpers import make_postgresql_db

    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    db = make_postgresql_db()
    db._async_session_factory = sessions
    provider = "test_directory_" + uuid.uuid4().hex
    tenant = os.environ["TENANT"]
    identity = PrincipalRef(
        provider="auth0", issuer="https://issuer.test", subject=uuid.uuid4().hex + "@clients", kind="service"
    )
    families = []
    issued_tokens = {}
    conversation_id = "es384-" + uuid.uuid4().hex

    class _PersistedScopeResolver:
        async def resolve_scope_path(self, *, principal, scope):
            return None

        async def resolve_validated_scope_path(self, *, principal, path):
            return ScopePath(
                segments=tuple(
                    ScopeOption(
                        ref=ref,
                        display_name=ref.scope_id,
                        parent_ref=path[index - 1] if index else None,
                    )
                    for index, ref in enumerate(path)
                )
            )

    async def database():
        assert connection.get_current_tenant() == tenant
        return db

    monkeypatch.setattr(connection, "get_database", database)
    monkeypatch.setattr(tenant_config_service, "get_database", database)
    monkeypatch.setattr(_scoped_storage_common, "get_database", database)
    monkeypatch.setattr(runtime_session_service, "get_database", database)
    monkeypatch.setattr(runtime_session_service.config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", provider)
    monkeypatch.setattr(
        config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SECRET", SecretStr("test-runtime-session-secret-32-bytes")
    )
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SCOPES", "agentflow:*")
    registry_snapshot = plugin_registry.snapshot()
    plugin_registry.register_provider("scope_resolver", provider, _PersistedScopeResolver())
    try:
        async with connection.tenant_context(tenant):
            await ScopedConfigOverrideService().upsert_override(
                provider=provider,
                scope_type="account",
                scope_id="one",
                override_document={"settings": {"capabilities": {"memoryEnabled": False}}},
            )
        old = await auth_principals._get_machine_principal(
            Request({"type": "http", "headers": []}),
            "verified-external-token",
            claims={
                "sub": identity.subject,
                "iss": identity.issuer,
                "tenant": tenant,
                "azp": "client-id",
                "scope": "agentflow:conversations",
            },
        )
        partitions = []
        issue_counts = []
        for account, lifetime in (("one", 600), ("two", 17)):
            segments = []
            for index in range(0 if account == "one" else 32):
                ref = ScopeRef(provider=provider, scope_type="group", scope_id=f"group-{index}")
                segments.append(
                    ScopeOption(ref=ref, display_name=ref.scope_id, parent_ref=segments[-1].ref if segments else None)
                )
            segments.append(
                ScopeOption(
                    ref=ScopeRef(provider=provider, scope_type="account", scope_id=account),
                    display_name=account,
                    parent_ref=segments[-1].ref if segments else None,
                )
            )
            issue_statements = []

            def record_statement(
                _connection, _cursor, statement, _parameters, _context, _many, recorded=issue_statements
            ):
                recorded.append(statement)

            sa.event.listen(engine.sync_engine, "before_cursor_execute", record_statement)
            result = await issue_machine_runtime_session(
                MachineRuntimeSessionRequest(
                    identity=identity,
                    tenant_name=tenant,
                    scope_path=ScopePath(segments=tuple(segments)),
                    grants=("agentflow:conversations",),
                    lifetime_seconds=lifetime,
                    client_id="client-id",
                )
            )
            sa.event.remove(engine.sync_engine, "before_cursor_execute", record_statement)
            # Count the complete issuance path at 1 and 33 scope nodes.
            families.append(result.sessionFamily)
            if account == "one":
                issued_tokens["owner"] = result.accessToken
            issue_counts.append(len(issue_statements))
            claims = await auth_verifiers._verify_runtime_session_token(result.accessToken)
            assert claims["exp"] == result.expiresAt
            assert claims["exp"] - claims["iat"] == min(lifetime, 300)
            principal = await auth_runtime_session._build_runtime_session_principal(claims)
            assert principal.user_id == old.user_id == identity.user_id
            assert principal.credential_identity == old.credential_identity
            assert principal.auth0_client_id == old.auth0_client_id == "client-id"
            assert principal.token_scopes == ("agentflow:conversations",)
            assert principal_has_scope(principal, "agentflow:conversations")
            assert not principal_has_scope(principal, "agentflow:agent:chat")
            assert not principal_has_scope(principal, "agentflow:admin")
            assert principal.runtime_provider == provider
            assert principal.runtime_scope_path[-1]["scopeId"] == account
            partitions.append(current_runtime_scope_partition())
            if account == "one":
                async with sessions() as session, session.begin():
                    session.add(
                        Conversation(
                            id=conversation_id,
                            origin_type="user_chat",
                            owner_user_id=identity.user_id,
                            scope_partition_key=partitions[0],
                        )
                    )
                    await session.flush()
                    session.add(
                        ConversationGrant(
                            id=uuid.uuid4().hex,
                            conversation_id=conversation_id,
                            grantee_type="user",
                            grantee_id=identity.user_id,
                            access_level="owner",
                            grant_source="owner",
                        )
                    )
            assert await ConversationGrantStore(db).verify_conversation_access(
                conversation_id, identity.user_id, scope_partition_key=current_runtime_scope_partition()
            ) is (account == "one")
            settings = merge_runtime_effective_settings(user_settings_fixture(), principal)
            assert settings["capabilities"]["memoryEnabled"] is (account != "one")
            assert settings["capabilities"]["memoryLearningEnabled"] is False
            assert settings["capabilities"]["chatSearchEnabled"] is False
            context = build_request_context(current_user=principal, user_settings=settings, user_timezone=None)
            assert context.budget_context == principal.runtime_budget_context
            assert context.budget_context.funder_subject.subject_id == tenant
            assert (
                context.budget_context.actor_subject.identity_key
                == old.runtime_budget_context.actor_subject.identity_key
            )
            assert context.budget_context.guardrail_identity == old.runtime_budget_context.guardrail_identity
            assert context.memory_enabled is (account != "one")
            # Signature verification rejects token-level grants tampering.
            claims["scope"] = "agentflow:*"
            tampered = jwt.encode(claims, "different-signing-key-at-least-32-bytes", algorithm="HS256")
            from fastapi import HTTPException

            with pytest.raises(HTTPException) as caught:
                await auth_verifiers._verify_runtime_session_token(tampered)
            assert caught.value.status_code == 401
        assert partitions[0] != partitions[1]
        assert issue_counts[0] > 0
        assert issue_counts[0] == issue_counts[1]

        # Exercise the actual bearer-auth dependency and real viewer grant check
        # with two signed runtime sessions sharing the same runtime partition.
        no_grant_identity = PrincipalRef(
            provider="auth0", issuer="https://issuer.test", subject=uuid.uuid4().hex + "@clients", kind="service"
        )
        owner_scope_path = ScopePath(
            segments=(
                ScopeOption(
                    ref=ScopeRef(provider=provider, scope_type="account", scope_id="one"),
                    display_name="one",
                ),
            )
        )
        no_grant_session = await issue_machine_runtime_session(
            MachineRuntimeSessionRequest(
                identity=no_grant_identity,
                tenant_name=tenant,
                scope_path=owner_scope_path,
                grants=("agentflow:conversations",),
                lifetime_seconds=300,
                client_id="client-id",
            )
        )
        families.append(no_grant_session.sessionFamily)

        custom_metrics = {
            "debug_capture": True,
            "primary_input_tokens": 10,
            "primary_context_window_size": 100,
            "primary_context_usage_summary": {
                "version": 1,
                "context_window_tokens": 100,
                "detail_available": True,
                "categories": [{"id": "instructions", "label": "System instructions", "tokens": 10, "item_count": 1}],
            },
            "primary_context_usage_detail": {
                "version": 1,
                "model": "integration/test-model",
                "categories": [
                    {
                        "id": "instructions",
                        "label": "System instructions",
                        "tokens": 10,
                        "items": [
                            {
                                "id": "instructions-1",
                                "label": "System instructions 1",
                                "source_type": "system_message",
                                "tokens": 10,
                                "content": "A clean captured instruction.",
                                "metadata": {},
                                "render_order": 0,
                            }
                        ],
                    }
                ],
            },
        }
        metric = SimpleNamespace(conversation_id=conversation_id, custom_metrics=custom_metrics)
        metric_db = SimpleNamespace(get_execution_metrics=AsyncMock(return_value=[metric]))
        monkeypatch.setattr(conversation_inspection, "ExecutionMetricStore", lambda owner: owner)
        monkeypatch.setattr(conversation_inspection, "get_database", AsyncMock(return_value=metric_db))
        monkeypatch.setattr(
            conversation_inspection,
            "load_artifact_privacy_context",
            AsyncMock(
                return_value=ArtifactPrivacyContext(
                    draft_ids=frozenset(),
                    delegated_call_ids=frozenset(),
                    producer_types={},
                    private_result_call_ids=frozenset(),
                )
            ),
        )
        async with AsyncClient(transport=ASGITransport(app=asgi_app), base_url="http://test") as client:
            allowed = await client.get(
                f"/api/v1/conversations/{conversation_id}/context-usage/call_context",
                headers={"Authorization": f"Bearer {issued_tokens['owner']}"},
            )
            denied = await client.get(
                f"/api/v1/conversations/{conversation_id}/context-usage/call_context",
                headers={"Authorization": f"Bearer {no_grant_session.accessToken}"},
            )
        assert allowed.status_code == 200
        assert allowed.json()["detail"]["categories"][0]["items"][0]["content"] == "A clean captured instruction."
        assert denied.status_code == 404
        assert denied.json()["detail"] == "Conversation not found"
        metric_db.get_execution_metrics.assert_awaited_once_with("call_context")
    finally:
        plugin_registry.restore(registry_snapshot)
        set_auth_principal(None)
        async with sessions() as session, session.begin():
            await session.execute(sa.text("DELETE FROM conversations WHERE id=:id"), {"id": conversation_id})
            for family in families:
                await session.execute(
                    sa.text("DELETE FROM runtime_session_generations WHERE session_family=:family"), {"family": family}
                )
            await session.execute(
                sa.text("DELETE FROM scoped_config_overrides WHERE provider=:provider"), {"provider": provider}
            )
        await engine.dispose()
