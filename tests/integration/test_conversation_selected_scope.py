"""Real PostgreSQL reads enforce the same selected boundary on every surface."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException, Request
import pytest

from agentflow_core.app.endpoints import conversations, scope_selection
from agentflow_core.app.endpoints.scope_payload import scope_path_payload
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, Conversation
from agentflow_core.execution.runtime_partition import (
    bind_request_selected_scope,
    bound_scope_partition,
    clear_request_selected_scope_for_testing,
)
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import ConversationScopePolicy, ScopeOption, ScopePath, ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_conversation_read_efficiency import endpoint_kwargs

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_creation_scope_survives_aggregate_reads_and_cannot_be_spoofed(processing_tenant, monkeypatch):
    monkeypatch.setattr(scope_selection.config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    principal = authenticated_principal_fixture(
        user_id="scope-creator", tenant_name=processing_tenant, token_scopes=["agentflow:admin"]
    )
    path = []
    created = []
    expected = {}
    try:
        for kind, name in [("product", "Sandbox"), ("hq", "Example HQ"), ("account", " Example Location ")]:
            ref = ScopeRef(provider="directory", scope_type=kind, scope_id=str(uuid4()))
            path.append(ScopeOption(ref=ref, display_name=name, parent_ref=path[-1].ref if path else None))
            selected = scope_selection.principal_with_verified_scope(
                principal, provider_id="directory", scope_path=ScopePath(segments=tuple(path))
            )
            bind_request_selected_scope(selected)
            set_auth_principal(principal)  # Router binding survives reauthentication.
            conversation = await ConversationService.create_conversation(
                owner_user_id=principal.user_id,
                metadata={"creation_scope": {"status": "recorded", "path": [{"scope_id": "spoofed"}]}},
            )
            created.append(conversation.id)
            expected[conversation.id] = {
                "status": "recorded",
                "version": 1,
                "path": [
                    {
                        "provider": s.ref.provider,
                        "scope_type": s.ref.scope_type,
                        "scope_id": s.ref.scope_id,
                        "display_name": s.display_name,
                    }
                    for s in path
                ],
            }
        # An explicit partition must not borrow an unrelated ambient selection.
        unresolved = await ConversationService.create_conversation(
            owner_user_id=principal.user_id, scope_partition_key="scope:v1:sha256:" + "a" * 64
        )
        clear_request_selected_scope_for_testing()
        legacy = await ConversationService.create_conversation(owner_user_id=principal.user_id)
        request = Request({"type": "http", "headers": [], "query_string": b""})
        page = await conversations.list_all_conversations(
            **endpoint_kwargs(
                conversations.list_all_conversations, request=request, current_user=principal, scope="tenant"
            )
        )
        rows = {row.id: row.model_dump(mode="json")["creation_scope"] for row in page.conversations}
        assert {id: rows[id] for id in created} == expected
        assert rows[legacy.id] == {"status": "unknown"}
        assert rows[unresolved.id] == {"status": "partition_only"}
        saved = await ConversationService.get_conversation(created[0])
        assert saved is not None
        assert saved.creation_scope.model_dump(mode="json")["path"] == expected[created[0]]["path"]
        assert saved.scope_partition_key == canonical_scope_partition(
            processing_tenant, scope_path_payload(ScopePath(segments=(path[0],)))
        )
        # A signed session's path is frozen independently of the Admin selector.
        set_auth_principal(
            principal.model_copy(
                update={
                    "token_use": "runtime_session",
                    "runtime_provider": "directory",
                    "runtime_scope_path": tuple(scope_path_payload(ScopePath(segments=(path[0],)))),
                    "token_claims": {"scope_partition_enforced": True, "scope_partition": saved.scope_partition_key},
                }
            )
        )
        signed = await ConversationService.create_conversation(owner_user_id=principal.user_id)
        assert signed.creation_scope == saved.creation_scope
        # A key-only background binding must not borrow that session's path.
        with bound_scope_partition(saved.scope_partition_key):
            key_only = await ConversationService.create_conversation(owner_user_id=principal.user_id)
            assert key_only.creation_scope is None
        with bound_scope_partition(saved.scope_partition_key, creation_scope=saved.creation_scope):
            background = await ConversationService.create_conversation(owner_user_id=principal.user_id)
            assert background.creation_scope == saved.creation_scope
        origin_id = str(uuid4())
        original, first = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=principal.user_id,
            origin_type="user_chat",
            origin_id=origin_id,
        )
        set_auth_principal(
            principal.model_copy(
                update={
                    "runtime_provider": "directory",
                    "runtime_scope_path": (
                        {**scope_path_payload(ScopePath(segments=(path[0],)))[0], "displayName": "Renamed product"},
                    ),
                }
            )
        )
        reused, second = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=principal.user_id,
            origin_type="user_chat",
            origin_id=origin_id,
        )
        assert first is True and second is False and reused.id == original.id
        assert reused.creation_scope == original.creation_scope
    finally:
        clear_request_selected_scope_for_testing()


@pytest.mark.parametrize("group,unit", [("hq", "account"), ("division", "team"), ("region", "plant")])
async def test_selected_reads_are_isolated(processing_tenant, monkeypatch, group, unit):
    principal = authenticated_principal_fixture(
        user_id="selected-admin", tenant_name=get_current_tenant(), token_scopes=["agentflow:admin"]
    )

    def option(kind, id, parent=None):
        return ScopeOption(
            ref=ScopeRef(provider="directory", scope_type=kind, scope_id=id),
            display_name=id,
            parent_ref=parent.ref if parent else None,
        )

    root = option("product", "product-a")
    hq = option(group, "hq-a", root)
    empty_hq = option(group, "hq-empty", root)
    sibling_hq = option(group, "hq-b", root)
    a = option(unit, "a", hq)
    b = option(unit, "b", hq)
    c = option(unit, "a", sibling_hq)
    paths = {"product-a": (root,), "hq-a": (root, hq), "a": (root, hq, a), "hq-empty": (root, empty_hq)}

    async def resolve(*, principal, scope):
        return ScopePath(segments=paths[scope.scope_id])

    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "directory")
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "directory")
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")

    class Policy(ConversationScopePolicy):
        resolve_scope_path = staticmethod(resolve)

        def conversation_read_scope(self, *, path):
            return {"product": "tenant", group: frozenset({unit}), unit: "exact"}[path.leaf.scope_type]

    resolver = SimpleNamespace(resolve_scope_path=resolve) if group == "hq" else Policy()
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: resolver)
    monkeypatch.setattr(
        scope_selection.plugin_registry,
        "get_scope_directory_provider",
        lambda _: SimpleNamespace(
            list_scope_options=AsyncMock(
                side_effect=lambda *, principal, parent: (
                    [a, b] if parent == hq.ref and principal.tenant_name == processing_tenant else []
                )
            )
        ),
    )
    db = await get_database()
    agent_id = str(uuid4())
    ids = [str(uuid4()) for _ in range(8)]
    partitions = [
        canonical_scope_partition(
            processing_tenant,
            [{"provider": s.ref.provider, "scopeType": s.ref.scope_type, "scopeId": s.ref.scope_id} for s in path],
        )
        for path in [
            (root, hq, a),
            (root, hq, b),
            (root, sibling_hq, c),
            (root, hq),
            (root, empty_hq),
            (root, sibling_hq),
        ]
    ] + [None, canonical_scope_partition("foreign", scope_path_payload(ScopePath(segments=(root, hq, a))))]
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Selected{agent_id}", is_system_agent=False))
        await session.flush()
        session.add_all(
            [
                Conversation(
                    id=id,
                    title=f"Selected {index}",
                    agent_id=agent_id,
                    owner_user_id=principal.user_id if index == 0 else canonical_test_user_id("other-user"),
                    scope_partition_key=partition,
                    origin_type="user_chat",
                    extra_metadata={},
                )
                for index, (id, partition) in enumerate(zip(ids, partitions, strict=True))
            ]
        )
        await session.commit()

    if group == "hq":
        # A previously unsupported selection must not turn either route into a 403.
        request = Request(
            {
                "type": "http",
                "headers": [
                    (b"x-agentflow-scope-provider", b"directory"),
                    (b"x-agentflow-scope-type", b"division"),
                    (b"x-agentflow-scope-id", b"hq-a"),
                ],
            }
        )
        kwargs = {"request": request, "current_user": principal, "scope": "tenant"}
        counts = await conversations.count_conversation_inbox(
            **endpoint_kwargs(conversations.count_conversation_inbox, agent_id=agent_id, **kwargs)
        )
        assert counts.all == len(ids)
        assert await conversations.list_conversation_artifacts(conversation_id=ids[-1], **kwargs) == []

    for kind, target, allowed in [
        (unit, "a", ids[:1]),
        (group, "hq-a", [*ids[:2], ids[3]]),
        (group, "hq-empty", [ids[4]]),
        ("product", "product-a", ids),
    ]:
        request = Request(
            {
                "type": "http",
                "query_string": b"",
                "headers": [
                    (b"x-agentflow-scope-provider", b"directory"),
                    (b"x-agentflow-scope-type", kind.encode()),
                    (b"x-agentflow-scope-id", target.encode()),
                ],
            }
        )
        page = await conversations.list_all_conversations(
            **endpoint_kwargs(
                conversations.list_all_conversations,
                request=request,
                current_user=principal,
                scope="tenant",
                agent_id=agent_id,
            )
        )
        assert {item.id for item in page.conversations} == set(allowed)
        assert page.next_cursor is None and page.has_more is False
        counts = await conversations.count_conversation_inbox(
            **endpoint_kwargs(
                conversations.count_conversation_inbox,
                request=request,
                current_user=principal,
                scope="tenant",
                agent_id=agent_id,
            )
        )
        # Only adopters apply the selected list boundary to counts and artifacts.
        supplemental_ids = ids if group == "hq" else allowed
        assert counts.all == len(supplemental_ids)
        for endpoint in [
            conversations.list_conversation_artifacts,
            conversations.get_conversation,
            conversations.get_conversation_info_view,
            conversations.get_conversation_timeline,
        ]:
            for id in ids:
                kwargs = {"request": request, "current_user": principal, "scope": "tenant", "conversation_id": id}
                if id in (supplemental_ids if endpoint is conversations.list_conversation_artifacts else allowed):
                    result = await endpoint(**kwargs)
                    if endpoint is conversations.list_conversation_artifacts:
                        assert result == []
                    elif endpoint is conversations.get_conversation:
                        assert result["id"] == id
                    elif endpoint is conversations.get_conversation_info_view:
                        assert result.conversation_id == id
                    else:
                        assert result["conversation"]["id"] == id
                else:
                    with pytest.raises(HTTPException) as error:
                        await endpoint(**kwargs)
                    assert error.value.status_code == 404


async def test_admin_diagnostics_respect_signed_runtime_partition_without_selection_headers(processing_tenant):
    own_partition = "scope:v1:sha256:" + "a" * 64
    sibling_partition = "scope:v1:sha256:" + "b" * 64
    principal = authenticated_principal_fixture(
        user_id=f"signed-admin-{uuid4()}",
        tenant_name=processing_tenant,
        token_scopes=["agentflow:admin"],
        token_use="runtime_session",
        token_claims={"scope_partition_enforced": True, "scope_partition": own_partition},
    )
    set_auth_principal(principal)
    db = await get_database()
    agent_id, own_id, sibling_id = (str(uuid4()) for _ in range(3))
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Signed{agent_id}", is_system_agent=False))
        await session.flush()
        session.add_all(
            [
                Conversation(
                    id=id,
                    title="Scoped diagnostic",
                    agent_id=agent_id,
                    owner_user_id=principal.user_id,
                    scope_partition_key=partition,
                    origin_type="user_chat",
                    extra_metadata={},
                )
                for id, partition in [(own_id, own_partition), (sibling_id, sibling_partition)]
            ]
        )
        await session.commit()

    request = Request({"type": "http", "headers": []})
    own = await conversations.get_conversation_info_view(
        request=request, current_user=principal, scope="tenant", conversation_id=own_id
    )
    assert own.conversation_id == own_id
    with pytest.raises(HTTPException) as error:
        await conversations.get_conversation_info_view(
            request=request, current_user=principal, scope="tenant", conversation_id=sibling_id
        )
    assert error.value.status_code == 404
