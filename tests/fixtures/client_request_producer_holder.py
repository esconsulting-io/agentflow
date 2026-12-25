"""Hold actual admitted producer cleanup so a test can kill it without running finalizers."""

import asyncio
from contextlib import AsyncExitStack
import json
import sys
from uuid import uuid4

from agentflow_core import cancellation
from agentflow_core.batch import client_request_cancellation
from agentflow_core.context.call_registration import register_call
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.execution import root_turn, root_turn_authority, root_turn_leases
from tests.fixtures.principals import set_full_context_fixture


async def hold(tenant: str, owner: str, conversation_id: str, agent_id: str) -> None:
    set_full_context_fixture(None, tenant, owner, agent_id)
    # The request's auth dependency binds the routing tenant alongside the principal.
    set_current_tenant(tenant)
    correlation, root_call_id = f"client_{uuid4().hex}", f"agent_{uuid4().hex}"
    prepared = await client_request_cancellation.prepare_client_request_scope(correlation)
    async with AsyncExitStack() as resources:
        admission = await client_request_cancellation.admit_client_request_root(
            client_call_id=correlation,
            scope_id=prepared.scope_id,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            agent_id=agent_id,
        )
        resources.push_async_callback(client_request_cancellation.record_client_request_producer_drained, admission)
        token = await register_call(root_call_id, tenant=tenant, user_id=owner, require_distributed=True)
        resources.push_async_callback(cancellation.deregister_call, root_call_id)
        assert not token.is_set()
        run = await ConversationService.create_run(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            user_id=owner,
            metadata={"agent_id": agent_id},
        )
        lease = await resources.enter_async_context(
            root_turn.hold_root_turn(tenant_id=tenant, conversation_id=conversation_id, run_id=run.id)
        )
        with root_turn_authority.bind_root_turn(lease):
            await client_request_cancellation.begin_client_request_execution(admission)
            await ConversationService.finalize_run(run.id, status="completed")
            print(
                json.dumps({"scope_id": prepared.scope_id, "client_call_id": correlation, "root": root_call_id}),
                flush=True,
            )
            # A terminal response alone is not cleanup. Keep renewing real root
            # authority until SIGKILL, even if the cancellation token is set.
            await asyncio.Event().wait()


if __name__ == "__main__":
    cancellation._DISTRIBUTED_ACTIVE_LEASE_SECONDS = 2
    cancellation._DISTRIBUTED_ACTIVE_RENEW_SECONDS = 1
    root_turn.ROOT_TURN_LEASE_SECONDS = root_turn_leases.ROOT_TURN_LEASE_SECONDS = 4
    root_turn.ROOT_TURN_RENEWAL_SECONDS = 1
    asyncio.run(hold(*sys.argv[1:5]))
