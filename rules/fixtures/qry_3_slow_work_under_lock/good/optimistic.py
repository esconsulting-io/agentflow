from sqlalchemy import text

from agentflow_core.citations.egress import expand_owned_citation_messages


async def set_default(self, session, tenant_id, model):
    credentials = await self.resolve_litellm_credentials(tenant_id, model)
    await self._lock_model_policy_state_in_session(session)
    return credentials


async def checkpoint(session, prefix):
    expanded = await expand_owned_citation_messages(prefix, session=session)
    await session.execute(text("SELECT append_seq FROM conversations WHERE id = :id FOR UPDATE"), {"id": 1})
    return expanded


async def outer(session, query):
    await session.execute(query.with_for_update())

    async def later(provider):
        await provider.discover_models()

    return later
