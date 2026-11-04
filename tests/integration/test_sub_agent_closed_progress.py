"""Closed-task progress preserves completed effects without crossing delegated ownership boundaries."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.batch.job_store import get_status, sub_agent_async_job_id
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import (
    Agent,
    AgentSubagents,
    ArtifactInstance,
    BatchJob,
    ConversationGrant,
    ConversationPart,
)
from framework.execution.runtime_partition import bound_scope_partition
from framework.models.agent_models import AgentConfig
from framework.services.conversation_service import ConversationService
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory
from tools.internal.background_sub_agents import get_sub_agent_progress

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


@contextmanager
def statements_for(db):
    statements = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize(("status", "access"), [("failed", "owner"), ("cancelled", "editor")])
async def test_closed_progress_exposes_bounded_effects_and_authorized_descendant_receipts(owned_tenant, status, access):
    """Fails on lost effects, private content, foreign subtree edges, revoked grants, or query fan-out."""
    user = canonical_test_user_id(RealTestDataFactory.create_unique_id("progress-owner"))
    agent_id = RealTestDataFactory.create_unique_id("progress-agent")
    set_full_context_fixture(None, owned_tenant, user, agent_id=agent_id)
    db = await get_database()
    await db.create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    research, analyst, writer, intruder = (
        f"{role}_{uuid4().hex}" for role in ("research", "analyst", "writer", "intruder")
    )
    for target in (research, analyst, writer, intruder):
        await db.create_agent(AgentConfig(id=target, name=target, is_system_agent=False))
    async with get_async_session() as session, session.begin():
        session.add_all(
            AgentSubagents(parent_id=parent, child_id=child, is_active=True)
            for parent, child in (
                (agent_id, research),
                (research, analyst),
                (analyst, writer),
                (intruder, analyst),
            )
        )
    root, manager = f"root_{uuid4().hex}", f"manager_{uuid4().hex}"
    partition = f"progress:{uuid4().hex}"
    now = datetime.now(timezone.utc)
    owner = user if access == "owner" else canonical_test_user_id("different-conversation-owner")
    with bound_scope_partition(partition):
        conversation = await ConversationService.create_conversation(owner_user_id=owner, agent_id=agent_id)
        task_id = sub_agent_async_job_id(conversation.id, manager)
        config = {
            "agent_id": agent_id,
            "conversation_id": conversation.id,
            "tool_call_id": manager,
            "tool_name": research,
            "parent_call_id": root,
            "root_call_id": root,
        }
        runtime = build_tool_runtime_context(
            call_id="inspect",
            parent_call_id=root,
            root_call_id=root,
            conversation_id=conversation.id,
            agent_id=agent_id,
            user_id=user,
            tenant_id=owned_tenant,
        )
        artifact_id = f"art_{uuid4().hex}"

        def job(call_id, parent_call_id, *, delegator=agent_id, target=research, **changes):
            values = {
                "id": sub_agent_async_job_id(conversation.id, call_id),
                "created_by_user_id": user,
                "status": "completed",
                "completed_at": now,
                "job_metadata": {
                    "operation": "sub_agent_async",
                    "tenant_id": owned_tenant,
                    "config": {
                        **config,
                        "tool_call_id": call_id,
                        "parent_call_id": parent_call_id,
                        "agent_id": delegator,
                        "tool_name": target,
                    },
                },
            }
            values.update(changes)
            return BatchJob(**values)

        def part(seq, **changes):
            values = {
                "id": f"part_{uuid4().hex}",
                "conversation_id": conversation.id,
                "seq": seq,
                "part_type": "agent_text",
                "call_id": manager,
                "parent_call_id": manager,
                "root_call_id": root,
                "content": f"public note {seq}",
                "status": "completed",
                "started_at": now.replace(tzinfo=None),
                "completed_at": now.replace(tzinfo=None),
                "extra_metadata": {},
                "display_metadata": {},
            }
            values.update(changes)
            return ConversationPart(**values)

        async def add_descendants(count, start=0):
            async with get_async_session() as session, session.begin():
                for index in range(start, start + count):
                    child = f"child_{index}"
                    session.add(job(child, manager, delegator=research, target=analyst))
                    session.add(
                        part(
                            200 + index,
                            parent_call_id=child,
                            call_id=f"effect_{index}",
                            part_type="tool_response",
                            tool_name="append_audit_note",
                            content=None,
                            input_data={"PRIVATE DESCENDANT ARGUMENT": index},
                            output_data={"PRIVATE DESCENDANT RESULT": index},
                        )
                    )

        async with get_async_session() as session, session.begin():
            if access == "editor":
                session.add(
                    ConversationGrant(
                        id=f"grant_{uuid4().hex}",
                        conversation_id=conversation.id,
                        grantee_type="user",
                        grantee_id=user,
                        access_level="editor",
                        grant_source="manual",
                    )
                )
            session.add(job(manager, root, status=status, error="provider failed api_key=private-error"))
            session.add_all([part(index) for index in range(1, 27)])
            session.add(
                part(
                    36,
                    part_type="tool_request",
                    tool_name="append_audit_note",
                    call_id="note-effect",
                    input_data={"PRIVATE REQUEST ARGUMENT": True},
                )
            )
            session.add(
                part(
                    37,
                    part_type="tool_response",
                    tool_name="append_audit_note",
                    call_id="note-effect",
                    output_data={"recorded": True, "note_id": "audit-note-one", "api_key": "private-key"},
                )
            )
            session.add(part(39, content="long public note " * 200))
            session.add(
                ArtifactInstance(
                    id=artifact_id,
                    conversation_id=conversation.id,
                    artifact_type="html_canvas",
                    content={"html": "PRIVATE DRAFT BODY"},
                    draft_owner_call_id=manager,
                )
            )
            session.add(
                part(
                    40,
                    part_type="tool_request",
                    tool_name="create_html_canvas",
                    call_id="draft-effect",
                    input_data={"html": "PRIVATE DRAFT BODY"},
                )
            )
            session.add(
                part(
                    41,
                    part_type="tool_response",
                    tool_name="create_html_canvas",
                    call_id="draft-effect",
                    output_data={
                        "artifact_id": artifact_id,
                        "artifact_type": "html_canvas",
                        "html": "PRIVATE DRAFT BODY",
                    },
                )
            )
            session.add(part(90, content="PRIVATE HIDDEN", extra_metadata={"ui_hidden": True}))
            session.add(part(91, content="PRIVATE REPLACED", replaced_at=now.replace(tzinfo=None)))
            session.add(part(92, part_type="agent_reasoning", content="PRIVATE REASONING"))
            session.add(part(93, root_call_id="foreign-root", content="PRIVATE FOREIGN ROOT"))
            session.add(part(94, parent_call_id="other-task", content="PRIVATE OTHER SCOPE"))
            session.add(job("grandchild", "child_0", delegator=analyst, target=writer))
            session.add(
                part(
                    350,
                    parent_call_id="grandchild",
                    call_id="nested-effect",
                    part_type="tool_response",
                    tool_name="save_record",
                    output_data={"PRIVATE NESTED RESULT": True},
                )
            )
            session.add(
                job(
                    "foreign-root",
                    manager,
                    job_metadata={
                        "operation": "sub_agent_async",
                        "tenant_id": owned_tenant,
                        "config": {
                            **config,
                            "tool_call_id": "foreign-root",
                            "parent_call_id": manager,
                            "root_call_id": "other-root",
                            "agent_id": research,
                            "tool_name": analyst,
                        },
                    },
                )
            )
            session.add(
                part(
                    353,
                    parent_call_id="foreign-root",
                    call_id="foreign-root-effect",
                    part_type="tool_response",
                    tool_name="PRIVATE FOREIGN ROOT RECEIPT",
                )
            )
            session.add(job("same-agent-foreign-parent", "another-manager", status="failed"))
            session.add(
                job("foreign-user", manager, delegator=research, target=analyst, created_by_user_id="other-user")
            )
            session.add(job("foreign-user-child", "foreign-user", delegator=analyst, target=writer))
            session.add(
                part(
                    351,
                    parent_call_id="foreign-user-child",
                    call_id="foreign-effect",
                    part_type="tool_response",
                    tool_name="PRIVATE FOREIGN BRIDGE",
                )
            )
            session.add(
                job(
                    "foreign-tenant",
                    manager,
                    job_metadata={
                        "operation": "sub_agent_async",
                        "tenant_id": "other-tenant",
                        "config": {
                            **config,
                            "tool_call_id": "foreign-tenant",
                            "parent_call_id": manager,
                            "agent_id": research,
                            "tool_name": analyst,
                        },
                    },
                )
            )
            session.add(
                part(
                    352,
                    parent_call_id="foreign-tenant",
                    call_id="foreign-tenant-effect",
                    part_type="tool_response",
                    tool_name="PRIVATE FOREIGN TENANT",
                )
            )
        async with get_async_session() as session, session.begin():
            # Both forged dispatchers/targets exist and own valid catalog links;
            # tenant, actor, conversation and root alone cannot prove the edge.
            for seq, call, parent, dispatcher, target in (
                (600, "foreign-agent", manager, intruder, analyst),
                (601, "foreign-deep-agent", "child_0", research, analyst),
                (602, "unassigned-target", manager, research, intruder),
            ):
                session.add(job(call, parent, delegator=dispatcher, target=target))
                session.add(
                    part(
                        seq,
                        parent_call_id=call,
                        call_id=f"{call}-effect",
                        part_type="tool_response",
                        tool_name="PRIVATE CROSS AGENT RECEIPT",
                        content=None,
                        output_data={"private": True},
                    )
                )
        await add_descendants(1)
        original_job = await get_status(task_id)
        with statements_for(db) as first_queries:
            first = await get_sub_agent_progress(task_id, runtime=runtime)
        assert first["status"] == status
        assert first["summary_mode"] == "recorded_partial"
        assert first["content_trust"] == "sub_agent_output"
        assert "cancellation does not roll them back" in first["summary"]
        assert len(first["recorded_activity"]) == 20
        assert any("audit-note-one" in row["content"] for row in first["recorded_activity"])
        assert any(row["content_truncated"] for row in first["recorded_activity"])
        assert all(len(row["content"]) <= 2000 for row in first["recorded_activity"])
        receipts = first["completed_descendant_tool_executions"]
        assert {row["call_id"] for row in receipts} == {"effect_0", "nested-effect"}
        assert all(
            set(row) == {"task_id", "part_id", "call_id", "tool_name", "status", "completed_at"} for row in receipts
        )
        assert first["completed_descendant_tool_executions_truncated"] is False
        encoded = json.dumps(first)
        assert "PRIVATE" not in encoded and "private-key" not in encoded and "private-error" not in encoded
        assert artifact_id not in encoded
        assert [row["seq"] for row in first["recorded_activity"]] == [*range(12, 27), 36, 37, 39, 40, 41]

        await add_descendants(99, start=1)
        with statements_for(db) as large_queries:
            large = await get_sub_agent_progress(task_id, runtime=runtime)
        assert len(large["completed_descendant_tool_executions"]) == 20
        assert large["completed_descendant_tool_executions_truncated"] is True
        assert len(first_queries) == len(large_queries) == (6 if status == "failed" else 5)
        assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in large_queries)
        assert (await get_status(task_id)) == original_job

        # Current worker/catalog binding cannot prove retired, renamed or
        # unassigned targets; keep the known anchor activity but exclude edges.
        async with get_async_session() as session, session.begin():
            await session.execute(sa.update(Agent).where(Agent.id == agent_id).values(is_active=False))
        retired_dispatcher = await get_sub_agent_progress(task_id, runtime=runtime)
        assert retired_dispatcher["recorded_activity"] == large["recorded_activity"]
        assert retired_dispatcher["completed_descendant_tool_executions"] == []
        async with get_async_session() as session, session.begin():
            await session.execute(sa.update(Agent).where(Agent.id == agent_id).values(is_active=True))
            await session.execute(sa.update(Agent).where(Agent.id == analyst).values(is_active=False))
        retired = await get_sub_agent_progress(task_id, runtime=runtime)
        assert retired["recorded_activity"] == large["recorded_activity"]
        assert retired["completed_descendant_tool_executions"] == []
        async with get_async_session() as session, session.begin():
            await session.execute(sa.update(Agent).where(Agent.id == analyst).values(is_active=True))
            await session.execute(sa.update(Agent).where(Agent.id == research).values(name=research + "_renamed"))
        renamed = await get_sub_agent_progress(task_id, runtime=runtime)
        assert renamed["recorded_activity"] == large["recorded_activity"]
        assert renamed["completed_descendant_tool_executions"] == []
        async with get_async_session() as session, session.begin():
            await session.execute(sa.update(Agent).where(Agent.id == research).values(name=research))
            await session.execute(
                sa.update(AgentSubagents)
                .where(
                    AgentSubagents.parent_id == research,
                    AgentSubagents.child_id == analyst,
                )
                .values(is_active=False)
            )
        revoked = await get_sub_agent_progress(task_id, runtime=runtime)
        assert revoked["recorded_activity"] == large["recorded_activity"]
        assert revoked["completed_descendant_tool_executions"] == []
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.update(AgentSubagents)
                .where(
                    AgentSubagents.parent_id == research,
                    AgentSubagents.child_id == analyst,
                )
                .values(is_active=True)
            )
        restored = await get_sub_agent_progress(task_id, runtime=runtime)
        assert restored["completed_descendant_tool_executions"] == large["completed_descendant_tool_executions"]

        with bound_scope_partition("wrong-partition"), pytest.raises(PermissionError, match="no longer authorized"):
            await get_sub_agent_progress(task_id, runtime=runtime)
        wrong_parent = replace(runtime, execution=replace(runtime.execution, parent_call_id="another-manager"))
        with pytest.raises(PermissionError, match="immediate delegating parent"):
            await get_sub_agent_progress(task_id, runtime=wrong_parent)
        with pytest.raises(PermissionError, match="immediate delegating parent"):
            await get_sub_agent_progress(
                sub_agent_async_job_id(conversation.id, "same-agent-foreign-parent"), runtime=runtime
            )
        if access == "editor":
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.update(ConversationGrant)
                    .where(ConversationGrant.conversation_id == conversation.id, ConversationGrant.grantee_id == user)
                    .values(access_level="viewer")
                )
            with pytest.raises(PermissionError, match="no longer authorized"):
                await get_sub_agent_progress(task_id, runtime=runtime)
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.update(ConversationGrant)
                    .where(ConversationGrant.conversation_id == conversation.id, ConversationGrant.grantee_id == user)
                    .values(revoked_at=now.replace(tzinfo=None))
                )
            with pytest.raises(PermissionError, match="no longer authorized"):
                await get_sub_agent_progress(task_id, runtime=runtime)
