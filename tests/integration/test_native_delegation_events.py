"""Native waits retain their actual claimed invocation; Stop drains only its admitted work.

Real HTTP admission, PostgreSQL, Redis, worker/outbox and agent/provider turn loops. The provider and
scope directory are the external ownership boundaries. No ToolRuntime, accepted job, or admission row
is manufactured here.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import json
import os
import re
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from app.endpoints import (
    cancellation as cancellation_endpoint,
    delegation_events as event_endpoint,
    execution as execution_endpoint,
)
from app.endpoints.scope_selection import principal_with_verified_scope
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from config import settings
from framework.batch.job_store import current_job_claim, job_claim_scope
from framework.cancellation import is_call_active
from framework.context.tool_context import get_agent_id, get_auth_principal
from framework.database.connection import get_database, tenant_context
from framework.execution.runtime_partition import bound_scope_partition
from framework.extensions import bind_current_delegation_event_target
from framework.models.agent_models import AgentConfig
from framework.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping,
)
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import plugin_registry
from framework.registry import tool_registry
from framework.security.redaction import redact_value
from framework.services.conversation_root_turn_service import detached_root_turn
from framework.services.delegation_events import inspect_delegation_event_target
from framework.services.tool_service import ToolService
from framework.tools.runtime_context import ToolRuntimeContext, tool_runtime_scope
from framework.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.background_children import (
    MODEL,
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


@dataclass
class NativeScenario:
    mode: str = "wait"
    root_failed: bool = False
    hold_retry_root: bool = False
    finish_owned_work: bool = False
    registration_name: str = field(default_factory=lambda: f"native_registration_{uuid4().hex[:10]}")
    target_ready: asyncio.Event = field(default_factory=asyncio.Event)
    creator_may_finish: asyncio.Event = field(default_factory=asyncio.Event)
    parent_active: asyncio.Event = field(default_factory=asyncio.Event)
    descendant_active: asyncio.Event = field(default_factory=asyncio.Event)
    late_reply_released: asyncio.Event = field(default_factory=asyncio.Event)
    independent_active: asyncio.Event = field(default_factory=asyncio.Event)
    parent_may_finish: asyncio.Event = field(default_factory=asyncio.Event)
    descendant_may_finish: asyncio.Event = field(default_factory=asyncio.Event)
    independent_may_finish: asyncio.Event = field(default_factory=asyncio.Event)
    completion_dispatch_may_start: asyncio.Event = field(default_factory=asyncio.Event)
    targets: list[Any] = field(default_factory=list)
    runtimes: list[ToolRuntimeContext] = field(default_factory=list)
    claims: list[Any] = field(default_factory=list)

    async def register(self, *, runtime: ToolRuntimeContext) -> dict[str, str]:
        target = await bind_current_delegation_event_target(runtime=runtime)
        self.targets.append(target)
        self.runtimes.append(runtime)
        self.claims.append(current_job_claim())
        self.target_ready.set()
        await asyncio.wait_for(self.creator_may_finish.wait(), timeout=30)
        return target.model_dump(mode="json")

    async def script(self, call: ProviderCall):
        last = call.last_tool_results()
        requested_tools = call._tool_names_by_id().values()
        if "INDEPENDENT-B-ROOT" in call.last_user_text():
            self.independent_active.set()
            await asyncio.wait_for(self.independent_may_finish.wait(), timeout=60)
            return ["Independent B completed."]
        if call.agent == "DefaultSubAgent":
            self.descendant_active.set()
            await asyncio.wait_for(self.descendant_may_finish.wait(), timeout=60)
            return ["Descendant response after Stop boundary."]
        if call.agent == "MainAgent":
            if "exact completion proposal " in call.last_user_text():
                proposal_match = re.search(r"exact completion proposal ([^\s;]+)", call.last_user_text())
                task_match = re.search(r'task_id="([^\"]+)"', call.last_user_text())
                assert proposal_match is not None and task_match is not None
                return [
                    ToolUse(
                        "message_sub_agent",
                        {
                            "task_id": task_match.group(1),
                            "completion_review": {
                                "proposal_part_id": proposal_match.group(1),
                                "disposition": "accept",
                            },
                        },
                    )
                ]
            if self.hold_retry_root:
                self.independent_active.set()
                await asyncio.wait_for(self.independent_may_finish.wait(), timeout=60)
                return ["The actual retry completed."]
            if "START-NATIVE" in call.last_user_text() and not last:
                request = {"message": "NATIVE-CHILD", "blocking": False}
                if self.mode == "parent_review":
                    request["completion_mode"] = "parent_review"
                return [ToolUse("ResearchAgent", request)]
            if self.root_failed and "ResearchAgent" in last:
                return ProviderError("root response failed after child admission")
            return ["Native work accepted."]
        if not call.tool_names or call.tool_choice == {"type": "none"}:
            return ["Native final budget reached."]
        if self.registration_name not in requested_tools and not last:
            return [ToolUse(self.registration_name, {})]
        if self.mode == "stop":
            if "DefaultSubAgent" not in requested_tools:
                return [ToolUse("DefaultSubAgent", {"message": "A-DESCENDANT", "blocking": False})]
            self.parent_active.set()
            await asyncio.wait_for(self.parent_may_finish.wait(), timeout=60)
            if self.finish_owned_work:
                return ["The original delegated work completed."]
            self.late_reply_released.set()
            return [ToolUse("DefaultSubAgent", {"message": "FORBIDDEN-LATE-A-DESCENDANT", "blocking": False})]
        if self.registration_name in last:
            binding = json.loads(last[self.registration_name])
            return [ToolUse("wait_for_event", {"binding_id": binding["binding_id"], "timeout_seconds": 60})]
        # Keep asking for actual tool work until the SAVED four-round budget forces the final answer.
        if "wait_for_event" in last:
            delivered = json.loads(last["wait_for_event"])
            assert delivered == {"status": "delivered", "delivery_id": "delivery-one", "event": {"value": 731}}
            if self.mode == "parent_review":
                return ["Native event result is ready for parent review."]
        return [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]

    def release_all(self) -> None:
        self.creator_may_finish.set()
        self.parent_may_finish.set()
        self.descendant_may_finish.set()
        self.independent_may_finish.set()
        self.completion_dispatch_may_start.set()


class Directory:
    """A controlled external directory; all Core identity/claim checks remain real."""

    def __init__(self, tenant: str, owner: str, *, provider: str | None = None):
        self.tenant, self.owner = tenant, owner
        self.ref = ScopeRef(
            provider=provider or f"native-{uuid4().hex[:10]}", scope_type="account", scope_id="owned-account"
        )
        self.other_ref = ScopeRef(provider=self.ref.provider, scope_type="account", scope_id="other-owned-account")
        self.tenant_ref = ScopeRef(provider=self.ref.provider, scope_type="tenant", scope_id=tenant)
        self.assertion = f"native-directory-assertion-{uuid4().hex}"
        self.auth_principal: AuthPrincipal | None = None
        self.sessions: dict[str, dict[str, Any]] = {}
        self.path = ScopePath(segments=(ScopeOption(ref=self.ref, display_name="Owned account"),))
        self.allow_before_failure: int | None = None
        self.failures_remaining = 0
        self.unavailable_calls = 0
        self.revoke_after_success = False

    async def authenticate(self, *, token, headers, metadata) -> AuthPrincipal | None:
        # The external identity provider is controlled; issuance, snapshots and signed verification are Core-owned.
        return self.auth_principal if token == self.assertion else None

    async def resolve_scope_path(self, *, principal: AuthPrincipal, scope: ScopeRef) -> ScopePath | None:
        if scope == self.tenant_ref:
            if principal.user_id != self.owner or principal.tenant_name != self.tenant:
                raise PermissionError("Tenant scope access was denied")
            # The issuer represents a verified tenant-level human session with
            # no selected path as None, never as an invalid empty ScopePath.
            return None
        return await self.resolve_validated_scope_path(principal=principal, path=(scope,))

    async def resolve_validated_scope_path(self, *, principal: AuthPrincipal, path: tuple[ScopeRef, ...]) -> ScopePath:
        if (
            principal.user_id != self.owner
            or principal.tenant_name != self.tenant
            or path not in {(self.ref,), (self.other_ref,)}
        ):
            raise PermissionError("Directory owner/path access was denied")
        if self.allow_before_failure is not None:
            if self.allow_before_failure:
                self.allow_before_failure -= 1
            elif self.revoke_after_success:
                raise PermissionError("Directory access was revoked")
            elif self.failures_remaining:
                self.failures_remaining -= 1
                self.unavailable_calls += 1
                raise PluginProviderUnavailableError("Directory temporarily unavailable")
        return ScopePath(segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_id) for ref in path))

    async def resolve_tenant_mapping(self, *, principal: AuthPrincipal, scope: ScopeRef | None = None) -> TenantMapping:
        if (
            principal.user_id != self.owner
            or principal.tenant_name != self.tenant
            or scope not in {None, self.ref, self.other_ref}
        ):
            raise PermissionError("Tenant mapping access was denied")
        return TenantMapping(
            provider=self.ref.provider, scope=self.tenant_ref if scope is None else scope, tenant_name=self.tenant
        )


def app_for(principal: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    app.include_router(cancellation_endpoint.router, prefix="/api/v1")
    app.include_router(event_endpoint.router, prefix="/api/v1")
    from app.endpoints import batches, conversations, runtime_auth

    app.include_router(batches.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.include_router(runtime_auth.router, prefix="/api/v1")

    async def authenticated_actor():
        previous, previous_agent = get_auth_principal(), get_agent_id()
        async with tenant_context(principal.tenant_name):
            set_full_context_fixture(None, principal.tenant_name, principal.user_id, auth_principal=principal)
            try:
                yield principal
            finally:
                assert previous is not None
                set_full_context_fixture(
                    None, previous.tenant_name, previous.user_id, previous_agent, auth_principal=previous
                )

    if principal is not None:
        app.dependency_overrides[get_current_principal] = authenticated_actor
        app.dependency_overrides[get_current_user] = authenticated_actor
    return app


@asynccontextmanager
async def native_scenario(
    monkeypatch, scenario: NativeScenario, *, scoped: bool = False, session_mode: str | None = None
):
    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(settings, "REDIS_URL", redis_url)
    plugin_snapshot = plugin_registry.snapshot()
    from app.endpoints import shared
    from framework.agents.database_registry import DatabaseBackedRegistry

    try:
        previous_registry = shared.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with background_children(monkeypatch) as start:
            harness = await start(scenario.script)
            principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
            monkeypatch.setattr(tool_registry, "_tools_by_name", dict(tool_registry._tools_by_name))
            monkeypatch.setattr(tool_registry, "_tools_by_id", dict(tool_registry._tools_by_id))
            directory = None
            try:
                if scoped or session_mode is not None:
                    directory = Directory(
                        harness.tenant, harness.user_id, provider=principal.identity.provider if session_mode else None
                    )
                    plugin_registry.register_provider("scope_resolver", directory.ref.provider, directory)
                    plugin_registry.register_provider("tenant_mapping", directory.ref.provider, directory)
                    monkeypatch.setattr(
                        settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", session_mode != "unpartitioned_paths"
                    )
                    monkeypatch.setattr(settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", directory.ref.provider)
                    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", directory.ref.provider)
                    if session_mode is None:
                        path = await directory.resolve_validated_scope_path(
                            principal=to_plugin_auth_principal(principal), path=(directory.ref,)
                        )
                        principal = principal_with_verified_scope(
                            principal, provider_id=directory.ref.provider, scope_path=path
                        )
                        set_full_context_fixture(
                            None,
                            harness.tenant,
                            harness.user_id,
                            harness.agent_ids["MainAgent"],
                            auth_principal=principal,
                        )
                        from framework.services.conversation_service import ConversationService

                        conversation = await ConversationService.create_conversation(
                            owner_user_id=harness.user_id,
                            agent_id=harness.agent_ids["MainAgent"],
                            title="Native scoped work",
                        )
                        harness.conversation_id = conversation.id
                tool = Tool(
                    name=scenario.registration_name,
                    description="Register this native test invocation.",
                    func=scenario.register,
                    strict_runtime_contract=True,
                    requires_background_run=True,
                    cache="never",
                )
                tool_registry.register_tool(tool)
                await tool_registry.sync_system_tools_to_db(await get_database())
                row = await ToolService.get_tool_by_name(tool.name)
                assert row is not None
                db = await get_database()
                await db.assign_tool_to_agent(harness.agent_ids["ResearchAgent"], row.id)
                if scenario.mode == "wait":
                    calculator = await ToolService.get_tool_by_name("calculator")
                    assert calculator is not None
                    await db.assign_tool_to_agent(harness.agent_ids["ResearchAgent"], calculator.id)
                await db.update_agent(harness.agent_ids["ResearchAgent"], {"max_turns": 4, "enable_reflection": False})
                from app.endpoints.shared import invalidate_agent_resource_runtime_cache

                await invalidate_agent_resource_runtime_cache(
                    harness.agent_ids["ResearchAgent"], tools=True, operation="native_test_registration"
                )
                if session_mode is not None:
                    assert directory is not None
                    from framework.execution import runtime_session_tokens

                    monkeypatch.setattr(
                        runtime_session_tokens.settings,
                        "AGENTFLOW_RUNTIME_SESSION_SECRET",
                        f"native-session-{uuid4().hex}",
                    )
                    monkeypatch.setattr(settings, "AGENTFLOW_RUNTIME_AUTH_PROVIDER", directory.ref.provider)
                    directory.auth_principal = to_plugin_auth_principal(principal)
                    plugin_registry.register_provider("runtime_auth", directory.ref.provider, directory)
                    # Exchange and every token use go through the real issuer/verifier, without an auth override.
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app_for(None)), base_url="http://native"
                    ) as client:
                        for label, ref in (
                            (("A", None),)
                            if session_mode == "tenant_partition"
                            else (("A", directory.ref), ("B", directory.other_ref))
                        ):
                            payload: dict[str, Any] = {"token": directory.assertion}
                            if ref is not None:
                                payload["scope"] = {
                                    "provider": ref.provider,
                                    "scopeType": ref.scope_type,
                                    "scopeId": ref.scope_id,
                                }
                            exchanged = await client.post("/api/v1/auth/runtime/exchange", json=payload)
                            assert exchanged.status_code == 200, exchanged.text
                            directory.sessions[label] = exchanged.json()
                            if session_mode == "tenant_partition":
                                scoped_context = directory.sessions[label]["scopedContext"]
                                assert scoped_context["scopePath"] == []
                                assert scoped_context["fallback"] == {
                                    "tenantLevel": True,
                                    "reason": "scope_resolution_unavailable",
                                }
                        client.headers["Authorization"] = f"Bearer {directory.sessions['A']['accessToken']}"
                        shell = await client.post(
                            "/api/v1/conversations",
                            json={"agent_id": harness.agent_ids["MainAgent"], "title": "Signed native work"},
                        )
                        assert shell.status_code == 200, shell.text
                        harness.conversation_id = shell.json()["conversation"]["id"]
                        signed_principal = get_auth_principal()
                        assert signed_principal is not None and signed_principal.token_use == "runtime_session"
                        assert signed_principal.user_id == principal.user_id
                        yield harness, client, signed_principal, directory
                else:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app_for(principal)), base_url="http://native"
                    ) as client:
                        yield harness, client, principal, directory
            finally:
                scenario.release_all()
    finally:
        shared.set_agent_registry(previous_registry)
        plugin_registry.restore(plugin_snapshot)


async def create_independent_root(harness: BackgroundChildren, principal):
    agent = await (await get_database()).create_agent(
        AgentConfig(
            id=str(uuid4()),
            name=f"IndependentRoot{uuid4().hex[:10]}",
            created_by_user_id=principal.user_id,
            is_system_agent=False,
            enable_reflection=False,
            llm_config={"model": MODEL, "temperature": 0.0},
        )
    )
    harness.agent_ids["IndependentRoot"] = agent.id
    return agent


async def start_root(
    harness: BackgroundChildren,
    client: httpx.AsyncClient,
    *,
    agent: str = "MainAgent",
    message: str = "START-NATIVE",
    correlation: str | None = None,
):
    correlation = f"native-{uuid4().hex}" if correlation is None else correlation
    message_id = f"up_{uuid4().hex[:12]}"
    prepared = await client.post("/api/v1/cancel/client-request/prepare", json={"client_call_id": correlation})
    assert prepared.status_code == 200, prepared.text
    body = {
        "message": message,
        "conversation_id": harness.conversation_id,
        "message_id": message_id,
        "model": MODEL,
        "stream": False,
        "call_id": correlation,
        "durable_cancellation": True,
        "durable_cancellation_scope_id": prepared.json()["scope_id"],
    }
    response = await client.post(f"/api/v1/agents/{harness.agent_ids[agent]}/chat", json=body)
    assert response.status_code == 200, response.text
    return prepared.json(), body, response.json()


async def claim_facts(harness: BackgroundChildren, task_id: str):
    result = await harness.execute(
        "SELECT claim_token, claim_generation, failed_attempts FROM batch_jobs WHERE id=:id", {"id": task_id}
    )
    return result.mappings().one()


@pytest.mark.parametrize("session_mode", [None, "tenant_partition", "unpartitioned_paths"])
async def test_actual_native_wait_is_inert_then_resumes_the_same_job_without_resetting_budget(
    monkeypatch, session_mode
):
    scenario = NativeScenario()
    if session_mode is None:
        from framework.services import llm_request_snapshot_service, outbox_service
        from framework.services.outbox_handlers import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT

        monkeypatch.setattr(llm_request_snapshot_service, "LLM_REQUEST_SNAPSHOT_ENABLED", True)
        apply_snapshot = outbox_service._handlers[HANDLER_RECORD_LLM_REQUEST_SNAPSHOT]

        async def retain_actual_snapshot(payload, *, session):
            raise RuntimeError("Snapshot persistence is temporarily unavailable until the native producer parks")

        monkeypatch.setitem(outbox_service._handlers, HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, retain_actual_snapshot)
    async with native_scenario(monkeypatch, scenario, session_mode=session_mode) as (
        harness,
        client,
        principal,
        directory,
    ):
        prepared, body, response = await start_root(harness, client)
        assert response["run_status"] == "completed"
        await asyncio.wait_for(scenario.target_ready.wait(), timeout=30)
        (target,) = scenario.targets
        inspected = await client.post("/api/v1/delegation-events/inspect", json=target.model_dump(mode="json"))
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["state"] == "bound"
        assert inspected.json()["job_status"] == "processing"
        identity = inspected.json()["runtime_identity"]
        from framework.services.conversation_service import ConversationService

        (root,) = await ConversationService.list_runs(harness.conversation_id, message_id=body["message_id"])
        assert identity["root_call_id"] == root.root_call_id and identity["admitting_call_id"] == root.root_call_id
        assert identity["principal_id"] == principal.user_id and identity["tenant_id"] == harness.tenant
        if session_mode == "tenant_partition":
            from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition

            assert identity["scope_partition_key"] == canonical_scope_partition(harness.tenant, [])
            assert identity["scope_path"] == []
            assert prepared["scope_partition_key"] == identity["scope_partition_key"]
            assert prepared["authorization_scope_path"] == []
        elif session_mode == "unpartitioned_paths":
            assert identity["scope_partition_key"] is None
            assert identity["scope_path"] == [directory.ref.model_dump(mode="json")]
            assert prepared["scope_partition_key"] is None
            assert prepared["authorization_scope_path"] == identity["scope_path"]
        else:
            assert identity["scope_partition_key"] is None and identity["scope_path"] == []
        assert not [part for part in await harness.parts() if part.tool_name == "wait_for_event"]
        assert len([call for call in harness.provider.calls if call.agent == "ResearchAgent"]) == 1
        public_batch = await client.get(f"/api/v1/batches/{target.task_id}")
        assert public_batch.status_code == 200, public_batch.text
        assert "admitted_runtime_identity" not in public_batch.text and "event_wait" not in public_batch.text
        assert "_writer_intents" not in public_batch.text
        creator = await harness.job(target.task_id)
        accepted_identity = creator["metadata"]["config"]["admitted_runtime_identity"]
        scenario.creator_may_finish.set()
        parked = await harness.wait_for_status(target.task_id, {"queued"})
        assert parked["metadata"]["config"]["event_wait"]["state"] == "parked"
        assert (await claim_facts(harness, target.task_id))["claim_token"] is None
        checkpoint = parked["metadata"]["config"]["event_wait"]["turn_budget_checkpoint"]
        assert checkpoint["turn"] == 2 and checkpoint["base_max_turns"] == 4
        assert not await is_call_active(target.task_id)
        if session_mode is None:
            # Real provider dispatch issued these intents under the first actual
            # claim; only actual close+drain may seal their parked generation.
            issued_claim = scenario.claims[0]
            phase_key = f"{issued_claim.generation}:{issued_claim.token}"
            phase = parked["metadata"]["_writer_intents"][phase_key]
            assert phase["owner_id"] == issued_claim.owner_id and phase["generation"] == issued_claim.generation
            assert phase["sealed"] is True and phase["outcome"] == "parked"
            assert phase["outbox_ids"]
            retained_ids = list(phase["outbox_ids"])
            observations = await harness.execute(
                "SELECT id, handler, payload FROM persistence_outbox WHERE id=ANY(CAST(:ids AS uuid[]))",
                {"ids": retained_ids},
            )
            rows = list(observations.mappings())
            assert {str(row["id"]) for row in rows} == set(retained_ids)
            assert all(row["handler"] == HANDLER_RECORD_LLM_REQUEST_SNAPSHOT for row in rows)
            assert all(row["payload"]["writer"]["job_id"] == target.task_id for row in rows)
            monkeypatch.setitem(outbox_service._handlers, HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, apply_snapshot)
            await harness.execute(
                "UPDATE persistence_outbox SET next_retry_at=NOW() WHERE id=ANY(CAST(:ids AS uuid[]))",
                {"ids": retained_ids},
            )
            await outbox_service.drain_outbox(limit=50)
            assert phase_key not in (await harness.job(target.task_id))["metadata"].get("_writer_intents", {})
            persisted = await harness.execute(
                "SELECT usage_event_key FROM llm_request_snapshots WHERE usage_event_key=ANY(CAST(:keys AS text[]))",
                {"keys": [row["payload"]["intent"]["usage_event_key"] for row in rows]},
            )
            assert set(persisted.scalars()) == {row["payload"]["intent"]["usage_event_key"] for row in rows}
        # Reusing the actually issued creator runtime/claim after drain cannot mint another binding.
        with (
            tool_runtime_scope(scenario.runtimes[0]),
            detached_root_turn(),
            job_claim_scope(scenario.claims[0]),
            pytest.raises(PermissionError),
        ):
            await bind_current_delegation_event_target(runtime=scenario.runtimes[0])
        wrong_scope = await client.post(
            "/api/v1/cancel/client-request/prepare", json={"client_call_id": "another-native-correlation"}
        )
        assert wrong_scope.status_code == 200
        rejected_message_id = f"up_{uuid4().hex[:12]}"
        rejected = await client.post(
            f"/api/v1/agents/{harness.agent_ids['MainAgent']}/chat",
            json={
                **body,
                "message_id": rejected_message_id,
                "durable_cancellation_scope_id": wrong_scope.json()["scope_id"],
            },
        )
        assert rejected.status_code == 404, rejected.text
        assert await ConversationService.list_runs(harness.conversation_id, message_id=rejected_message_id) == []
        assert len([call for call in harness.provider.calls if call.agent == "ResearchAgent"]) == 2
        if session_mode == "unpartitioned_paths":
            # A/B share the actor, tenant, conversation and physical None namespace, never authorization authority.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_for(None)),
                base_url="http://native",
                headers={"Authorization": f"Bearer {directory.sessions['B']['accessToken']}"},
            ) as other:
                prepared_b = await other.post(
                    "/api/v1/cancel/client-request/prepare", json={"client_call_id": body["call_id"]}
                )
                assert prepared_b.status_code == 200, prepared_b.text
                b_receipt = prepared_b.json()
                assert b_receipt["scope_partition_key"] is None
                assert b_receipt["authorization_scope_path"] == [directory.other_ref.model_dump(mode="json")]
                assert b_receipt["scope_id"] != prepared["scope_id"]
                before_parts = [(part.id, part.seq, part.status) for part in await harness.parts()]
                before_calls = len(harness.provider.calls)
                denied = await other.post("/api/v1/delegation-events/inspect", json=target.model_dump(mode="json"))
                assert denied.status_code == 404, denied.text
                denied = await other.post(
                    "/api/v1/cancel/client-request",
                    json={
                        "client_call_id": body["call_id"],
                        "scope_id": prepared["scope_id"],
                        "execution_principal_id": prepared["execution_actor"]["user_id"],
                    },
                )
                assert denied.status_code == 404, denied.text
                denied = await client.post(
                    "/api/v1/cancel/client-request",
                    json={
                        "client_call_id": body["call_id"],
                        "scope_id": b_receipt["scope_id"],
                        "execution_principal_id": b_receipt["execution_actor"]["user_id"],
                    },
                )
                assert denied.status_code == 404, denied.text
                denied = await other.post(
                    f"/api/v1/agents/{harness.agent_ids['MainAgent']}/chat",
                    json={**body, "message_id": f"up_{uuid4().hex[:12]}"},
                )
                assert denied.status_code == 404, denied.text
                assert [(part.id, part.seq, part.status) for part in await harness.parts()] == before_parts
                assert len(harness.provider.calls) == before_calls
                await create_independent_root(harness, principal)
                stop_b = {
                    "client_call_id": body["call_id"],
                    "scope_id": b_receipt["scope_id"],
                    "execution_principal_id": b_receipt["execution_actor"]["user_id"],
                }
                async with asyncio.TaskGroup() as tasks:
                    independent = tasks.create_task(
                        start_root(
                            harness,
                            other,
                            agent="IndependentRoot",
                            message="INDEPENDENT-B-ROOT",
                            correlation=body["call_id"],
                        )
                    )
                    try:
                        await asyncio.wait_for(scenario.independent_active.wait(), timeout=30)
                        stopped_b = await other.post("/api/v1/cancel/client-request", json=stop_b)
                        assert stopped_b.status_code == 200, stopped_b.text
                    finally:
                        scenario.independent_may_finish.set()
                    (_b_prepared, _b_body, b_response) = await asyncio.wait_for(independent, timeout=30)
                assert b_response["run_status"] == "cancelled"
                # Admission suppression can precede producer drain. Re-read the actual
                # durable receipt only after the real B request has closed.
                deadline = asyncio.get_running_loop().time() + 30
                while stopped_b.json()["status"] == "STOPPING":
                    assert asyncio.get_running_loop().time() < deadline, stopped_b.text
                    await asyncio.sleep(0.05)
                    stopped_b = await other.post("/api/v1/cancel/client-request", json=stop_b)
                    assert stopped_b.status_code == 200, stopped_b.text
                assert stopped_b.json()["status"] == "STOPPED" and stopped_b.json()["confirmed"] is True
                assert (await harness.job(target.task_id))["status"] == "queued"
                assert (await harness.job(target.task_id))["metadata"]["config"]["event_wait"]["state"] == "parked"
        delivered = await client.post(
            "/api/v1/delegation-events/deliver",
            json={
                "target": target.model_dump(mode="json"),
                "delivery_id": "delivery-one",
                "event": {"value": 731},
            },
        )
        assert delivered.status_code == 200 and delivered.json()["duplicate"] is False
        # This script deliberately requests tools until its saved four-round budget is exhausted.
        terminal = await harness.wait_for_status(target.task_id, {"failed"})
        assert terminal["id"] == target.task_id
        assert terminal["metadata"]["config"]["admitted_runtime_identity"] == accepted_identity
        assert len(scenario.targets) == 1
        parts = await harness.parts()
        child_call = terminal["metadata"]["config"]["tool_call_id"]
        (response,) = [part for part in parts if part.part_type == "sub_agent_response" and part.call_id == child_call]
        assert response.status == "failed"
        assert {
            key: response.extra_metadata[key]
            for key in ("terminal_outcome", "stop_reason", "truncated", "max_turns", "turns")
        } == {
            "terminal_outcome": "incomplete",
            "stop_reason": "max_turns",
            "truncated": True,
            "max_turns": 4,
            "turns": 4,
        }
        calculator_requests = [
            part
            for part in parts
            if part.part_type == "tool_request" and part.parent_call_id == child_call and part.tool_name == "calculator"
        ]
        assert len(calculator_requests) == 2
        waits = [part for part in parts if part.part_type == "tool_response" and part.tool_name == "wait_for_event"]
        assert [part.output_data for part in waits] == [
            {"status": "delivered", "delivery_id": "delivery-one", "event": {"value": 731}}
        ]
        assert [part.status for part in waits] == ["completed"]
        duplicate = await client.post(
            "/api/v1/delegation-events/deliver",
            json={
                "target": target.model_dump(mode="json"),
                "delivery_id": "delivery-one",
                "event": {"value": 731},
            },
        )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"] is True
        assert duplicate.json()["status"] == "delivered"
        conflict = await client.post(
            "/api/v1/delegation-events/deliver",
            json={
                "target": target.model_dump(mode="json"),
                "delivery_id": "delivery-two",
                "event": {"value": 732},
            },
        )
        assert conflict.status_code == 409
        research_calls = [call for call in harness.provider.calls if call.agent == "ResearchAgent"]
        assert len(research_calls) == 5
        assert all(call.tool_names and call.tool_choice != {"type": "none"} for call in research_calls[:4])
        assert not research_calls[-1].tool_names or research_calls[-1].tool_choice == {"type": "none"}
        assert prepared["execution_actor"]["subject"] == principal.identity.subject


@pytest.mark.asyncio
async def test_parent_review_shares_native_event_checkpoint_and_accepts_the_same_proposal(monkeypatch):
    """Fails if event wait and parent review diverge on checkpoint, resume boundary, or accepted model-call count."""
    scenario = NativeScenario(mode="parent_review")
    async with native_scenario(monkeypatch, scenario) as (harness, client, _principal, _directory):
        _prepared, _body, response = await start_root(harness, client)
        assert response["run_status"] == "completed"
        await asyncio.wait_for(scenario.target_ready.wait(), timeout=30)
        (target,) = scenario.targets
        scenario.creator_may_finish.set()
        parked = await harness.wait_for_status(target.task_id, {"queued"})
        config = parked["metadata"]["config"]
        assert config["event_wait"]["state"] == "parked"
        assert config["event_wait"]["turn_budget_checkpoint"]["turn"] == 2
        assert config["native_continuation"]["turn_budget_checkpoint"] is None

        delivered = await client.post(
            "/api/v1/delegation-events/deliver",
            json={
                "target": target.model_dump(mode="json"),
                "delivery_id": "delivery-one",
                "event": {"value": 731},
            },
        )
        assert delivered.status_code == 200 and delivered.json()["duplicate"] is False
        completed = await harness.wait_for_status(target.task_id, {"completed"})
        review = completed["metadata"]["completion_review"]
        assert review["phase"] == "accepted"
        assert review["proposal_revision"] == 0
        assert completed["metadata"]["config"]["event_wait"]["turn_budget_checkpoint"]["turn"] == 3
        assert completed["metadata"]["config"]["native_continuation"]["turn_budget_checkpoint"] is None

        research_calls = [call for call in harness.provider.calls if call.agent == "ResearchAgent"]
        assert len(research_calls) == 3
        parts = await harness.parts()
        waits = [part for part in parts if part.part_type == "tool_response" and part.tool_name == "wait_for_event"]
        assert [part.output_data for part in waits] == [
            {"status": "delivered", "delivery_id": "delivery-one", "event": {"value": 731}}
        ]
        proposals = [part for part in parts if part.extra_metadata.get("completion_proposal")]
        assert len(proposals) == 1 and review["proposal_part_id"] == proposals[0].id
        harness.assert_clean()


@pytest.mark.parametrize("stop_mode", ["native", "client_switched", "legacy_completed", "legacy_failed"])
async def test_retained_stop_drains_the_actual_producer_and_its_descendants_without_stopping_another_root(
    monkeypatch, stop_mode
):
    from framework.services.conversation_service import ConversationService
    from framework.utils.async_tasks import drain_background_tasks

    scenario = NativeScenario(mode="stop", root_failed=stop_mode == "legacy_failed")
    scenario.creator_may_finish.set()
    async with native_scenario(monkeypatch, scenario) as (harness, client, principal, _directory):
        prepared, body, response = await start_root(harness, client)
        expected_root_status = "failed" if scenario.root_failed else "completed"
        assert response["run_status"] == expected_root_status
        await asyncio.wait_for(scenario.parent_active.wait(), timeout=30)
        await asyncio.wait_for(scenario.descendant_active.wait(), timeout=30)
        (target,) = scenario.targets
        (original_root,) = await ConversationService.list_runs(harness.conversation_id, message_id=body["message_id"])
        original_run_identity = (
            original_root.id,
            original_root.started_at,
            original_root.completed_at,
            original_root.updated_at,
            original_root.status,
            original_root.root_call_id,
        )
        original_message = await ConversationService.get_conversation_part(
            body["message_id"], conversation_id=harness.conversation_id
        )
        before_children = await harness.background_task_ids("DefaultSubAgent")
        assert len(before_children) == 1
        old_cancelled = None
        cancellation_signals = []
        if stop_mode in {"native", "client_switched"}:
            from framework.batch import job_store, subtree_cancellation
            from framework.database.base import ConversationPartData
            from framework.services.execution_contract import build_execution_part_id
            from framework.utils.datetime_utils import utc_now_naive
            from tests.fixtures.conversation_history import insert_historical_conversation_parts

            # Explicit retained business history; the Stop source itself is the
            # actual admitted HTTP/runtime owner above, never this seeded row.
            old_call = f"old_cancelled_{uuid4().hex}"
            old_job = job_store.sub_agent_async_job_id(harness.conversation_id, old_call)
            source_job = await harness.job(before_children[0])
            source_config = source_job["metadata"]["config"]
            old_config = {
                key: source_config[key]
                for key in ("agent_id", "conversation_id", "tool_name", "parent_call_id", "root_call_id", "depth")
            }
            old_config["tool_call_id"] = old_call
            with detached_root_turn():
                old_seq = await ConversationService.reserve_conversation_part_seq_block(
                    harness.conversation_id, block_size=1
                )
                await insert_historical_conversation_parts(
                    ConversationPartData(
                        id=build_execution_part_id(harness.conversation_id, old_call),
                        conversation_id=harness.conversation_id,
                        part_type="sub_agent_request",
                        seq=old_seq,
                        call_id=old_call,
                        parent_call_id=old_config["parent_call_id"],
                        root_call_id=old_config["root_call_id"],
                        tool_name=old_config["tool_name"],
                        status="queued",
                        started_at=utc_now_naive(),
                        input_data={"input": "Already cancelled retained work"},
                    )
                )
                # The live batch worker claims queued jobs, and this seeded row carries no worker auth
                # marker, so it is created and cancelled in one transaction and is never visible as queued.
                db = await get_database()
                async with db.async_session_factory() as session, session.begin():
                    assert (
                        await job_store.create_job_in_session(
                            session,
                            job_id=old_job,
                            user_id=harness.user_id,
                            items=[],
                            metadata=job_store.JobMetadata(
                                operation="sub_agent_async", tenant_id=harness.tenant, config=old_config
                            ),
                        )
                        is None
                    )
                    assert await job_store.mark_cancelled_in_session(
                        session, old_job, "Stopped before this Stop intent"
                    )
            old_cancelled = (old_call, old_job)
            deliver = subtree_cancellation.deliver_call_cancellation

            async def record_signal(call_id, **kwargs):
                cancellation_signals.append(call_id)
                return await deliver(call_id, **kwargs)

            monkeypatch.setattr(subtree_cancellation, "deliver_call_cancellation", record_signal)
        independent = None
        independent_run = None
        if stop_mode == "client_switched":
            independent_agent = await create_independent_root(harness, principal)
            # A real second chat retargets the conversation to B; its blocked provider call must survive Stop A.
            independent = asyncio.create_task(
                start_root(harness, client, agent="IndependentRoot", message="INDEPENDENT-B-ROOT")
            )
            await asyncio.wait_for(scenario.independent_active.wait(), timeout=30)
            current = await ConversationService.get_conversation(harness.conversation_id)
            assert current.agent_id == independent_agent.id
            runs = await ConversationService.list_runs(harness.conversation_id, statuses=("running",))
            (independent_run,) = [run for run in runs if run.root_call_id != original_root.root_call_id]
        if stop_mode == "legacy_failed":
            from framework.services import background_follow_up_jobs

            persist_receipt = background_follow_up_jobs._persist_completion_receipt

            async def hold_root_completion(ownership, request):
                if request.conversation_id == harness.conversation_id and request.completion.job_id == target.task_id:
                    await asyncio.wait_for(scenario.completion_dispatch_may_start.wait(), SETTLE_TIMEOUT_SECONDS)
                return await persist_receipt(ownership, request)

            # Manager delivery selection already happened; the nested child can finish Research.
            # Hold only Research's root receipt, before its new input would supersede the failed turn.
            monkeypatch.setattr(background_follow_up_jobs, "_persist_completion_receipt", hold_root_completion)
            scenario.finish_owned_work = True
            scenario.parent_may_finish.set()
            scenario.descendant_may_finish.set()
            try:
                await harness.wait_for_status(target.task_id, {"completed"})
            except AssertionError as exc:
                child_call = (await harness.job(target.task_id))["metadata"]["config"]["tool_call_id"]
                evidence = {
                    "research_requests": [
                        {
                            "tool_choice": call.tool_choice,
                            "tool_names": sorted(call.tool_names),
                            "last_messages": call.messages[-2:],
                            "last_tool_results": call.last_tool_results(),
                        }
                        for call in harness.provider.calls
                        if call.agent == "ResearchAgent"
                    ],
                    "owned_parts": [
                        {
                            "id": part.id,
                            "seq": part.seq,
                            "type": part.part_type,
                            "status": part.status,
                            "tool_name": part.tool_name,
                            "content": part.content,
                            "output": part.output_data,
                            "metadata": part.extra_metadata,
                        }
                        for part in await harness.parts()
                        if part.call_id == child_call or part.parent_call_id == child_call
                    ],
                }
                raise AssertionError(redact_value(evidence, max_depth=12, max_items=100, max_string=16384)) from exc
            await harness.wait_for_status(before_children[0], {"completed"})
            completed_calls = {
                (await harness.job(job_id))["metadata"]["config"]["tool_call_id"]
                for job_id in (target.task_id, before_children[0])
            }
            completed_parts = await harness.parts()
            assert {
                part.call_id: part.status
                for part in completed_parts
                if part.part_type == "sub_agent_response" and part.call_id in completed_calls
            } == dict.fromkeys(completed_calls, "completed")
            research_calls = [call for call in harness.provider.calls if call.agent == "ResearchAgent"]
            assert len(research_calls) == 4
            assert all(call.tool_names and call.tool_choice != {"type": "none"} for call in research_calls)
            child_call = (await harness.job(target.task_id))["metadata"]["config"]["tool_call_id"]
            assert [
                (part.tool_name, part.status)
                for part in completed_parts
                if part.parent_call_id == child_call
                and part.part_type == "tool_request"
                and part.tool_name == scenario.registration_name
            ] == [(scenario.registration_name, "completed")]
            assert (
                len(
                    [
                        part
                        for part in completed_parts
                        if part.parent_call_id == child_call
                        and part.part_type == "sub_agent_request"
                        and part.tool_name == "DefaultSubAgent"
                    ]
                )
                == 1
            )
            scenario.root_failed = False
            scenario.hold_retry_root = True
            retry_correlation = f"native-retry-{uuid4().hex}"
            retry_scope = await client.post(
                "/api/v1/cancel/client-request/prepare", json={"client_call_id": retry_correlation}
            )
            assert retry_scope.status_code == 200, retry_scope.text
            independent = asyncio.create_task(
                client.post(
                    f"/api/v1/agents/{harness.agent_ids['MainAgent']}/chat",
                    json={
                        **body,
                        "retry_failed_turn": True,
                        "call_id": retry_correlation,
                        "durable_cancellation_scope_id": retry_scope.json()["scope_id"],
                    },
                )
            )
            provider_entry = asyncio.create_task(scenario.independent_active.wait())
            try:
                done, _pending = await asyncio.wait(
                    {independent, provider_entry}, timeout=30, return_when=asyncio.FIRST_COMPLETED
                )
                if independent in done:
                    early_response = await independent
                    raise AssertionError(
                        "Retry HTTP completed before its held provider: "
                        + str(
                            redact_value(
                                {"status_code": early_response.status_code, "body": early_response.text},
                                max_string=16384,
                            )
                        )
                    )
                assert provider_entry in done, "Retry did not reach its actual provider within 30 seconds"
            finally:
                provider_entry.cancel()
                with suppress(asyncio.CancelledError):
                    await provider_entry
            scenario.completion_dispatch_may_start.set()
            attempts = await ConversationService.list_runs(harness.conversation_id, message_id=body["message_id"])
            assert len(attempts) == 2
            (independent_run,) = [run for run in attempts if run.id != original_root.id]
            assert independent_run.status == "running"
            stop_jobs_before = await harness.execute(
                "SELECT id FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation'", {}
            )
            old_stop_ids = set(stop_jobs_before.scalars().all())
            ambiguous = await client.post(
                "/api/v1/cancel/conversation-message",
                json={
                    "conversation_id": harness.conversation_id,
                    "message_id": body["message_id"],
                    "require_unique_run": True,
                },
            )
            assert ambiguous.status_code == 409, ambiguous.text
            assert ambiguous.json() == {"detail": "Conversation run target is ambiguous; provide its exact run_id"}
            assert (await ConversationService.get_run(independent_run.id)).status == "running"
            assert await is_call_active(independent_run.root_call_id)
            assert (
                set(
                    (
                        await harness.execute(
                            "SELECT id FROM batch_jobs WHERE metadata->>'operation'='subtree_cancellation'", {}
                        )
                    )
                    .scalars()
                    .all()
                )
                == old_stop_ids
            )
            assert (await harness.job(target.task_id))["status"] == "completed"
        try:

            async def stop_once():
                if stop_mode == "native":
                    result = await client.post("/api/v1/delegation-events/cancel", json=target.model_dump(mode="json"))
                    assert result.status_code == 200, result.text
                    return result.json()
                if stop_mode == "client_switched":
                    result = await client.post(
                        "/api/v1/cancel/client-request",
                        json={
                            "client_call_id": body["call_id"],
                            "scope_id": prepared["scope_id"],
                            "execution_principal_id": prepared["execution_actor"]["user_id"],
                        },
                    )
                    assert result.status_code == 200, result.text
                    return result.json()
                result = await client.post(
                    "/api/v1/cancel/conversation-message",
                    json={
                        "conversation_id": harness.conversation_id,
                        "message_id": body["message_id"],
                        "run_id": original_root.id,
                    },
                )
                assert result.status_code == 409, result.text
                assert isinstance(result.json()["detail"], str)
                receipt = result.json()["cancellation_receipt"]
                assert receipt["protocol"] == "retained_run_v1"
                assert receipt["run_id"] == original_root.id and receipt["root_call_id"] == original_root.root_call_id
                return receipt

            first = await stop_once()
            # These two results are intentionally concurrent: the persisted Stop may finish before the HTTP read.
            assert first["status"] in {"STOPPING", "STOPPED"}, first
            assert first["confirmed"] is (first["status"] == "STOPPED")
            assert first["execution_actor"] == principal.identity.model_dump(mode="json")
            assert first["actor"] == principal.identity.model_dump(mode="json")
            assert first["tenant_id"] == harness.tenant and first["scope_partition_key"] is None
            if stop_mode == "native":
                slot = (await harness.job(target.task_id))["metadata"]["config"]["event_wait"]
                stop_id = slot["cancellation_job_id"]
                first_cutoff = slot["cancellation_requested_at"]
            elif stop_mode == "client_switched":
                result = await harness.execute(
                    "SELECT admission.stop_job_id, fence.stop_requested_at "
                    "FROM client_request_execution_admissions admission "
                    "JOIN client_request_cancellation_fences fence ON fence.id=admission.fence_id "
                    "WHERE admission.fence_id=:fence",
                    {"fence": prepared["scope_id"]},
                )
                stop_id, first_cutoff = result.one()
            else:
                stop_id = first["stop_job_id"]
            assert isinstance(stop_id, str)
            await harness.wait_for_status(stop_id, {"completed"})
            expected_child_status = "completed" if stop_mode == "legacy_failed" else "cancelled"
            await harness.wait_for_status(target.task_id, {expected_child_status})
            await harness.wait_for_status(before_children[0], {expected_child_status})
            final = await stop_once()
            assert final["status"] == "STOPPED" and final["confirmed"] is True
            repeat = await stop_once()
            assert repeat["status"] == "STOPPED" and repeat["confirmed"] is True
            if old_cancelled is not None:
                assert set(old_cancelled).isdisjoint(cancellation_signals)
                assert before_children[0] in cancellation_signals
                assert (await harness.job(old_cancelled[1]))["status"] == "cancelled"
                if stop_mode == "native":
                    assert (await harness.job(target.task_id))["metadata"]["config"]["event_wait"][
                        "cancellation_requested_at"
                    ] == first_cutoff
                else:
                    repeated = await harness.execute(
                        "SELECT stop_requested_at FROM client_request_cancellation_fences WHERE id=:fence",
                        {"fence": prepared["scope_id"]},
                    )
                    assert repeated.scalar_one() == first_cutoff
            stop_items = await harness.execute(
                "SELECT item_index, status, error, result FROM batch_job_items WHERE job_id=:id ORDER BY item_index",
                {"id": stop_id},
            )
            assert [tuple(row) for row in stop_items] == [(0, "completed", None, {"status": "completed"})]
            assert not await is_call_active(target.task_id)
            assert not await is_call_active(before_children[0])
            # Active modes release the original provider replies only after the proven drain.
            scenario.parent_may_finish.set()
            scenario.descendant_may_finish.set()
            if stop_mode == "legacy_failed":
                assert not scenario.late_reply_released.is_set()
            else:
                await asyncio.wait_for(scenario.late_reply_released.wait(), timeout=30)
            await drain_background_tasks()
            parts = await harness.parts()
            assert not [
                part
                for part in parts
                if part.part_type == "sub_agent_request"
                and (part.input_data or {}).get("message") == "FORBIDDEN-LATE-A-DESCENDANT"
            ]
            retained = await ConversationService.get_run(original_root.id)
            assert (
                retained.id,
                retained.started_at,
                retained.completed_at,
                retained.updated_at,
                retained.status,
                retained.root_call_id,
            ) == original_run_identity
            message = await ConversationService.get_conversation_part(
                body["message_id"], conversation_id=harness.conversation_id
            )
            assert (message.id, message.seq, message.started_at, message.content) == (
                original_message.id,
                original_message.seq,
                original_message.started_at,
                original_message.content,
            )
            if independent is not None:
                assert not independent.done()
                still_running = await ConversationService.get_run(independent_run.id)
                assert still_running.status == "running"
                assert await is_call_active(independent_run.root_call_id)
                scenario.independent_may_finish.set()
                independent_response = await asyncio.wait_for(independent, timeout=30)
                if stop_mode == "legacy_failed":
                    assert independent_response.status_code == 200, independent_response.text
                    assert independent_response.json()["run_status"] == "completed"
                else:
                    assert independent_response[2]["run_status"] == "completed"
        finally:
            scenario.release_all()
            if independent is not None and not independent.done():
                await asyncio.wait_for(independent, timeout=30)


@pytest.mark.parametrize("unavailable_attempts", [2, 3, pytest.param(None, id="revoked-permission-denied")])
async def test_scoped_native_access_denies_other_authority_and_bounds_real_resume_deferral(
    monkeypatch, processing_tenant, unavailable_attempts
):
    from framework.batch import internal_wake_jobs
    from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition

    # Keep the real finite policy/counter but use a short configured delay, rather than sleeping through 30/60s.
    monkeypatch.setattr(internal_wake_jobs, "INTERNAL_WAKE_RETRY_BACKOFF_SECONDS", 1)
    scenario = NativeScenario()
    scenario.creator_may_finish.set()
    async with native_scenario(monkeypatch, scenario, scoped=True) as (harness, client, principal, directory):
        _prepared, _body, response = await start_root(harness, client)
        assert response["run_status"] == "completed"
        await asyncio.wait_for(scenario.target_ready.wait(), timeout=30)
        (target,) = scenario.targets
        parked = await harness.wait_for_status(target.task_id, {"queued"})
        original_checkpoint = parked["metadata"]["config"]["event_wait"]["turn_budget_checkpoint"]
        original_identity = parked["metadata"]["config"]["admitted_runtime_identity"]
        assert original_identity["scope_partition_key"] is not None
        before_parts = [(part.id, part.seq, part.status) for part in await harness.parts()]
        before_calls = len(harness.provider.calls)
        for actor in (
            authenticated_principal_fixture(user_id="native-other-owner", tenant_name=harness.tenant),
            authenticated_principal_fixture(user_id=harness.user_id, tenant_name=processing_tenant),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_for(actor)), base_url="http://native"
            ) as other:
                denied = await other.post("/api/v1/delegation-events/inspect", json=target.model_dump(mode="json"))
                assert denied.status_code == 404, denied.text
                denied_delivery = await other.post(
                    "/api/v1/delegation-events/deliver",
                    json={
                        "target": target.model_dump(mode="json"),
                        "delivery_id": "foreign",
                        "event": {"value": 999},
                    },
                )
                assert denied_delivery.status_code == 404, denied_delivery.text
        other_partition = canonical_scope_partition(
            harness.tenant, [{"provider": directory.ref.provider, "scopeType": "account", "scopeId": "another-account"}]
        )
        with bound_scope_partition(other_partition), pytest.raises(PermissionError):
            await inspect_delegation_event_target(target)
        assert [(part.id, part.seq, part.status) for part in await harness.parts()] == before_parts
        assert len(harness.provider.calls) == before_calls
        # Delivery's own fresh directory check succeeds. Every subsequent actual worker authorization fails N times.
        directory.allow_before_failure = 1
        directory.failures_remaining = 0 if unavailable_attempts is None else unavailable_attempts
        directory.revoke_after_success = unavailable_attempts is None
        admitted = await client.post(
            "/api/v1/delegation-events/deliver",
            json={
                "target": target.model_dump(mode="json"),
                "delivery_id": "delivery-one",
                "event": {"value": 731},
            },
        )
        assert admitted.status_code == 200, admitted.text
        terminal = await harness.wait_for_status(target.task_id, {"failed"})
        assert directory.unavailable_calls == (0 if unavailable_attempts is None else unavailable_attempts)
        assert terminal["metadata"]["config"]["admitted_runtime_identity"] == original_identity
        claims = await claim_facts(harness, target.task_id)
        assert len(scenario.targets) == 1
        assert claims["claim_generation"] == (2 if unavailable_attempts is None else 4)
        if unavailable_attempts == 2:
            parts = await harness.parts()
            child_call = terminal["metadata"]["config"]["tool_call_id"]
            (response,) = [
                part for part in parts if part.part_type == "sub_agent_response" and part.call_id == child_call
            ]
            assert response.status == "failed"
            assert {
                key: response.extra_metadata[key]
                for key in ("terminal_outcome", "stop_reason", "truncated", "max_turns", "turns")
            } == {
                "terminal_outcome": "incomplete",
                "stop_reason": "max_turns",
                "truncated": True,
                "max_turns": 4,
                "turns": 4,
            }
            research_calls = [call for call in harness.provider.calls if call.agent == "ResearchAgent"]
            assert len(research_calls) == 5
            assert all(call.tool_names and call.tool_choice != {"type": "none"} for call in research_calls[:4])
            assert not research_calls[-1].tool_names or research_calls[-1].tool_choice == {"type": "none"}
            assert (
                len(
                    [
                        part
                        for part in parts
                        if part.part_type == "tool_request"
                        and part.parent_call_id == child_call
                        and part.tool_name == "calculator"
                    ]
                )
                == 2
            )
            assert [
                part.output_data
                for part in parts
                if part.part_type == "tool_response" and part.tool_name == "wait_for_event"
            ] == [{"status": "delivered", "delivery_id": "delivery-one", "event": {"value": 731}}]
            assert claims["failed_attempts"] == 2
            assert (
                terminal["metadata"]["config"]["event_wait"]["turn_budget_checkpoint"]["base_max_turns"]
                == original_checkpoint["base_max_turns"]
            )
        else:
            assert claims["failed_attempts"] == (0 if unavailable_attempts is None else 2)
            assert terminal["metadata"]["config"]["event_wait"]["turn_budget_checkpoint"] == original_checkpoint
            assert len([call for call in harness.provider.calls if call.agent == "ResearchAgent"]) == 2
            assert not [
                part
                for part in await harness.parts()
                if part.part_type == "tool_response" and part.tool_name == "wait_for_event"
            ]
        assert not await is_call_active(target.task_id)
        live_jobs = await harness.execute(
            "SELECT id FROM batch_jobs WHERE metadata->>'operation'='sub_agent_async' "
            "AND metadata->'config'->>'conversation_id'=:cid",
            {"cid": harness.conversation_id},
        )
        assert live_jobs.scalars().all() == [target.task_id]
