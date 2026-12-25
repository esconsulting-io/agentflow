"""Active-root input requires current source authority and stays bounded as peers finish."""

from __future__ import annotations

import copy
from dataclasses import replace
import json
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.artifact_authoring import ArtifactAuthoringScope
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.result_preview import get_full_tool_result
from agentflow_core.batch import background_follow_up, background_follow_up_jobs, job_store
from agentflow_core.batch.child_notice_receipts import pending_root_child_notices
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_reads import attach_child_notice_result
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.job_control import job_claim
from agentflow_core.database.migration_models import BatchJob, Conversation, ConversationGrant, ConversationPart
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn, detached_root_turn
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import canonical_test_user_id
from tests.integration.conftest import create_completed_sub_agent_source
from tests.integration.test_child_artifact_drafts import _create_report, _present
from tests.integration.test_sub_agent_closed_progress import statements_for

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


async def test_active_receipts_revalidate_current_authority_without_query_fanout(completion_intent):
    """Reject revoked/foreign/replaced/forged evidence while retaining every legitimate peer receipt."""
    state = completion_intent
    db = await get_database()
    expected: list[str] = []
    manager = ConversationMemoryManager()
    cache_runtime = build_tool_runtime_context(
        call_id=f"hydrate_{uuid4().hex}",
        parent_call_id="current_root",
        root_call_id="current_root",
        conversation_id=state.cid,
        agent_id=state.agent_id,
        tenant_id=state.tenant,
        user_id=state.owner,
        result_model="openai/gpt-5.4-mini",
        result_budget_tokens=tool_result_budget_tokens("openai/gpt-5.4-mini"),
    )

    async def denied_cache(runtime=cache_runtime):
        with pytest.raises(ToolError) as denied:
            await get_cached_result(state.call_id, runtime=runtime)
        assert denied.value.error_type == "CachedResultNotFound"

    async def read_and_fit():
        parts = await read()
        messages = []
        for part in parts:
            message = {"role": "user", "content": part.content}
            attach_child_notice_result(message, part)
            messages.append(message)
        await manager.fit_tool_messages_to_model(messages, model="openai/gpt-5.4-mini")
        return [part.id for part in parts]

    async def persist(payload):
        async with db.async_session_factory() as session, session.begin():
            job_id, request = await background_follow_up_jobs.enqueue_background_follow_up_job(
                session=session, payload=payload
            )
        claim = await job_store.mark_processing(job_id)
        assert claim is not None
        parsed_request = background_follow_up_jobs.BackgroundFollowUpPayload.model_validate(
            {
                key: value
                for key, value in request.items()
                if key not in {"model_policy_overlay", "budget_context", "runtime_scope_snapshot"}
            }
        )
        # Match the actual wake runner while the foreground's real lease stays held.
        with detached_root_turn(), job_claim.job_claim_scope(claim):
            await background_follow_up_jobs._persist_completion_receipt(claim, parsed_request)
        expected.append(background_follow_up.background_follow_up_seed_part_id(payload["job_id"]))
        return claim, parsed_request

    async def read(*, user=state.owner, agent=state.agent_id):
        return await pending_root_child_notices(
            conversation_id=state.cid, agent_id=agent, user_id=user, excluded_part_ids=set(), input_history=()
        )

    async def update(model, identity, **fields):
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.update(model).where(model.id == identity).values(**fields))

    # The parent may receive selected draft IDs, but storage/API/trace metadata
    # must never fetch or copy the artifact's private body.
    secret = "PRIVATE-UNPRESENTED-ARTIFACT-BODY"
    with bound_scope_partition(state.partition):
        child_scope = ArtifactAuthoringScope(state.cid, state.call_id, "original_root")
        draft = await _create_report(child_scope, body=secret)
        selected = await _present(child_scope, draft.id)
        response_id = build_execution_response_part_id(build_execution_part_id(state.cid, state.call_id))
        await update(ConversationPart, response_id, output_data={"result": selected, "type": "string"})
    first_claim, first_request = await persist(state.payload)
    with bound_scope_partition(state.partition):
        saved = await ConversationPartReadStore(db).get_conversation_part(expected[0])
        assert saved is not None
        serialized = json.dumps(saved.model_dump(), default=str)
        assert draft.id in serialized and secret not in serialized
        assert await ArtifactService.get_artifact(draft.id) is None
        public_result = await get_cached_result(state.call_id, runtime=cache_runtime)
        assert draft.id not in json.dumps(public_result) and secret not in json.dumps(public_result)
        parent_result = get_full_tool_result(public_result)
        assert parent_result["artifact_ids"] == [draft.id]
        assert parent_result["result"].strip() == "Here it is."
        assert secret not in json.dumps(parent_result)
        from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
        from agentflow_core.models.executable import EventType
        from agentflow_core.tools.registry import tool_registry
        from tests.integration.test_root_child_question_continuation import running_child

        sibling_call, sibling_ownership, sibling_root = await running_child(state)
        sibling_job = sibling_ownership.job_id
        child_agent = await AgentDefinitionStore(db).get_agent_by_name(state.child_name)
        assert child_agent is not None
        sibling_runtime = build_tool_runtime_context(
            call_id=f"artifact_alias_{uuid4().hex}",
            parent_call_id=sibling_call,
            root_call_id=sibling_root,
            conversation_id=state.cid,
            agent_id=child_agent.id,
            tenant_id=state.tenant,
            user_id=state.owner,
            result_model="openai/gpt-5.4-mini",
            result_budget_tokens=tool_result_budget_tokens("openai/gpt-5.4-mini"),
            request_context=RuntimeContext(
                memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DELEGATED, background_task_id=sibling_job
            ),
        )
        tool = tool_registry.get_tool("get_cached_result")
        assert tool is not None
        artifact_events = [event async for event in tool.run({"cache_id": draft.id}, runtime=sibling_runtime)]
        errors = [event.content for event in artifact_events if event.type == EventType.ERROR]
        assert errors and f"Artifact '{draft.id}' not found" in str(errors)
        assert secret not in str([event.content for event in artifact_events])

        run = await ConversationService.create_run(
            conversation_id=state.cid,
            root_call_id="current_root",
            user_id=state.owner,
            metadata={"agent_id": state.agent_id},
        )
        async with hold_root_turn(tenant_id=state.tenant, conversation_id=state.cid, run_id=run.id) as lease:
            with bind_root_turn(lease):
                with statements_for(db) as one_reads:
                    assert await read_and_fit() == expected
                for finding in range(99):
                    payload = await create_completed_sub_agent_source(state, finding=finding)
                    await persist(payload)
                with statements_for(db) as many_reads:
                    assert await read_and_fit() == expected
                # Two real issuer checks plus two selective reads, independent
                # of peer count; fitting adds no database/cache I/O.
                assert len(one_reads) == len(many_reads) == 4
                assert await read(agent=f"foreign-agent-{uuid4().hex}") == []
                foreign_user = canonical_test_user_id(uuid4().hex)
                assert await read(user=foreign_user) == []
                await denied_cache(
                    replace(cache_runtime, identity=replace(cache_runtime.identity, user_id=foreign_user))
                )
                await denied_cache(
                    replace(cache_runtime, identity=replace(cache_runtime.identity, agent_id="foreign-agent"))
                )
                with pytest.raises(ToolError) as missing_invocation:
                    await get_cached_result(
                        state.call_id,
                        runtime=replace(
                            cache_runtime,
                            execution=replace(cache_runtime.execution, parent_call_id=None, root_call_id=None),
                        ),
                    )
                assert missing_invocation.value.error_type == "MISSING_CONTEXT"
                with bound_scope_partition("foreign-partition"):
                    assert await read() == []
                    await denied_cache()

                foreign_owner = canonical_test_user_id(uuid4().hex)
                async with db.async_session_factory() as session, session.begin():
                    await session.execute(
                        sa.update(ConversationGrant)
                        .where(
                            ConversationGrant.conversation_id == state.cid, ConversationGrant.grantee_id == state.owner
                        )
                        .values(revoked_at=utc_now_aware())
                    )
                await update(Conversation, state.cid, owner_user_id=foreign_owner)
                assert await read() == []
                await denied_cache()
                grant_id = f"receipt-editor-{uuid4().hex}"
                async with db.async_session_factory() as session, session.begin():
                    session.add(
                        ConversationGrant(
                            id=grant_id,
                            conversation_id=state.cid,
                            grantee_type="user",
                            grantee_id=state.owner,
                            access_level="editor",
                        )
                    )
                assert [part.id for part in await read()] == expected
                await update(ConversationGrant, grant_id, access_level="viewer")
                assert await read() == []
                await denied_cache()
                await update(ConversationGrant, grant_id, access_level="editor", revoked_at=utc_now_aware())
                assert await read() == []
                await update(ConversationGrant, grant_id, revoked_at=None)

                source_id = state.payload["job_id"]
                source = await job_store.get_status(source_id)
                assert source is not None
                metadata = source["metadata"]

                response_id = build_execution_response_part_id(build_execution_part_id(state.cid, state.call_id))
                await update(ConversationPart, response_id, tool_name="different-producer")
                assert [part.id for part in await read()] == expected[1:]
                with pytest.raises(PermissionError, match="no current persisted result"):
                    await background_follow_up_jobs._persist_completion_receipt(first_claim, first_request)
                await update(ConversationPart, response_id, tool_name=metadata["config"]["tool_name"])
                await update(ConversationPart, response_id, replaced_at=utc_now_aware())
                assert [part.id for part in await read()] == expected[1:]
                await update(ConversationPart, response_id, replaced_at=None)
                await update(ConversationPart, expected[0], root_call_id="forged-delivery-root")
                assert [part.id for part in await read()] == expected[1:]
                with pytest.raises(ValueError, match="canonical persisted source identity"):
                    await Agent._rebuild_llm_history_from_parts(state.cid, parent_call_id=None)
                await update(
                    ConversationPart,
                    expected[0],
                    root_call_id=background_follow_up.background_follow_up_call_id(source_id),
                )

                # JSON numbers are not IDs, even if SQL text extraction could make
                # the corrupted source and its response appear to match.
                malformed = copy.deepcopy(metadata)
                malformed["config"]["root_call_id"] = 19
                await update(BatchJob, source_id, job_metadata=malformed)
                await update(ConversationPart, response_id, root_call_id="19")
                assert [part.id for part in await read()] == expected[1:]
                await update(BatchJob, source_id, job_metadata=metadata)
                await update(ConversationPart, response_id, root_call_id=metadata["config"]["root_call_id"])
                assert [part.id for part in await read()] == expected
                assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None

    assert await read() == []  # An unfenced caller cannot intake a running root's receipts.
