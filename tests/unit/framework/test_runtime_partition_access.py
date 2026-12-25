from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core import conversation_access
from agentflow_core.artifacts import writer as artifact_service
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.conversation_management import conversation_service
from agentflow_core.conversations import recall
from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.migration_models import Conversation
from agentflow_core.execution import runtime_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.utils.postgresql_helpers import make_postgresql_db
from tests.utils.principal_fakes import principal_namespace


def test_runtime_partitioning_is_inert_for_sessions_minted_before_activation(monkeypatch: pytest.MonkeyPatch):
    principal = principal_namespace(
        token_use="runtime_session",
        token_claims={"scope_partition": "scope:v1:sha256:" + "a" * 64},
    )
    monkeypatch.setattr(runtime_partition, "get_auth_principal", lambda: principal)

    assert runtime_partition.current_runtime_scope_partition() is None


def test_runtime_partitioning_follows_signed_session_activation_across_replicas(monkeypatch: pytest.MonkeyPatch):
    partition = "scope:v1:sha256:" + "a" * 64
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="auth0", issuer="https://issuer.test", subject="service@clients", kind="service"
        ),
        tenant_name="runtime_tenant",
        token_use="runtime_session",
        token_claims={"scope_partition": partition, "scope_partition_enforced": True},
    )
    monkeypatch.setattr(runtime_partition, "get_auth_principal", lambda: principal)

    assert runtime_partition.current_runtime_scope_partition() == partition


async def test_conversation_access_passes_runtime_partition_into_owning_query(
    monkeypatch: pytest.MonkeyPatch,
):
    database = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(
        conversation_access,
        "current_runtime_scope_partition",
        lambda: "fake:product:demo-product/fake:hq:demo-hq/fake:account:demo-account",
    )
    assert await conversation_access.verify_conversation_access("conv_existing", "auth0|alice")
    database.verify_conversation_access.assert_awaited_once_with(
        "conv_existing",
        "auth0|alice",
        required_access_level="viewer",
        scope_partition_key="fake:product:demo-product/fake:hq:demo-hq/fake:account:demo-account",
        session=None,
    )


async def test_conversation_catalog_reads_pass_runtime_partition(monkeypatch: pytest.MonkeyPatch):
    database = SimpleNamespace(
        list_conversations=AsyncMock(return_value=[]),
        count_conversations=AsyncMock(return_value=0),
        count_conversation_inbox=AsyncMock(
            return_value=SimpleNamespace(total=0, unread=0, needs_approval=0, needs_reply=0, needs_review=0)
        ),
        search_conversations=AsyncMock(return_value=[]),
        search_conversations_for_recall=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(conversation_service, "ConversationReadStore", lambda owner: owner)
    partition = "fake:product:demo-product/fake:hq:demo-hq/fake:account:demo-account"
    monkeypatch.setattr(conversation_service, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(conversation_service, "current_runtime_scope_partition", lambda: partition)

    await conversation_service.ConversationService.list_conversations(user_id="auth0|alice")
    await conversation_service.ConversationService.count_conversations(user_id="auth0|alice")
    await conversation_service.ConversationService.count_conversation_inbox(user_id="auth0|alice")
    await conversation_service.ConversationService.search_conversations("hello", user_id="auth0|alice")
    monkeypatch.setattr(recall, "ConversationReadStore", lambda owner: owner)
    monkeypatch.setattr(recall, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(recall, "current_runtime_scope_partition", lambda: partition)
    await recall.search_conversations_for_recall(
        "hello",
        user_id="auth0|alice",
        agent_id="agent-1",
    )

    assert database.list_conversations.await_args.kwargs["scope_partition_key"] == partition
    assert database.count_conversations.await_args.kwargs["scope_partition_key"] == partition
    assert database.count_conversation_inbox.await_args.kwargs["scope_partition_key"] == partition
    assert database.search_conversations.await_args.kwargs["scope_partition_key"] == partition
    assert database.search_conversations_for_recall.await_args.kwargs["scope_partition_key"] == partition


async def test_mark_conversation_read_passes_runtime_partition(monkeypatch: pytest.MonkeyPatch):
    database = SimpleNamespace(mark_conversation_read=AsyncMock(return_value=None))
    partition = "fake:product:demo-product/fake:hq:demo-hq/fake:account:athens"
    monkeypatch.setattr(conversation_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_service, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(conversation_service, "current_runtime_scope_partition", lambda: partition)

    assert await conversation_service.ConversationService.mark_read("conv_sibling", "auth0|alice") is None
    database.mark_conversation_read.assert_awaited_once_with(
        "conv_sibling",
        "auth0|alice",
        scope_partition_key=partition,
    )


@pytest.mark.parametrize("artifact_count", [1, 64])
async def test_artifact_catalog_reads_pass_runtime_partition_with_constant_io(
    monkeypatch: pytest.MonkeyPatch,
    artifact_count: int,
):
    expected_artifacts = [object() for _ in range(artifact_count)]
    database = SimpleNamespace(
        list_artifacts_for_user=AsyncMock(return_value=expected_artifacts),
        count_artifacts_for_user=AsyncMock(return_value=artifact_count),
    )
    partition = "fake:product:demo-product/fake:hq:demo-hq/fake:account:demo-account"
    monkeypatch.setattr(artifact_service, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "current_runtime_scope_partition", lambda: partition)

    assert await artifact_service.ArtifactWriter.list_artifacts_for_user("auth0|alice") == (
        expected_artifacts,
        artifact_count,
    )

    assert database.list_artifacts_for_user.await_args.kwargs["scope_partition_key"] == partition
    assert database.count_artifacts_for_user.await_args.kwargs["scope_partition_key"] == partition
    assert database.list_artifacts_for_user.await_count == 1
    assert database.count_artifacts_for_user.await_count == 1


def test_artifact_catalog_query_filters_by_runtime_partition() -> None:
    database = make_postgresql_db()
    partition = "fake:product:demo-product/fake:hq:demo-hq/fake:account:demo-account"

    filters = ArtifactStore(database)._artifact_list_filters(  # noqa: SLF001
        user_id="auth0|alice",
        artifact_type=None,
        state=None,
        exclude_artifact_types=(),
        scope_partition_key=partition,
    )

    partition_filter = next(
        expression
        for expression in filters
        if getattr(getattr(expression, "left", None), "name", None) == Conversation.scope_partition_key.name
    )
    assert partition_filter.right.value == partition


class _ConversationSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _model, _conversation_id):
        return SimpleNamespace(scope_partition_key="fake:account:sibling")


async def test_conversation_lookup_rejects_partition_mismatch_before_related_reads(monkeypatch):
    database = make_postgresql_db()
    database._async_session_factory = lambda: _ConversationSession()
    related_read = AsyncMock(side_effect=AssertionError("related conversation rows must not be read"))

    monkeypatch.setattr(ConversationReadStore, "conversation_has_active_agent_run", related_read)
    conversation = await ConversationStore(database).get_conversation(
        "conv_existing",
        user_id="auth0|alice",
        scope_partition_key="fake:account:demo-account",
    )

    assert conversation is None
    related_read.assert_not_awaited()
