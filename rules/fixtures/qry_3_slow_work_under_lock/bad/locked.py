from sqlalchemy import text

from agentflow_core.citations.egress import expand_owned_citation_messages


async def set_default(self, session, tenant_id, model):
    await self._lock_model_policy_state_in_session(session)
    await self.resolve_litellm_credentials(tenant_id, model)  # expect: QRY-3/slow-work-under-lock


async def checkpoint(session, prefix):
    await session.execute(text("SELECT extra_metadata FROM conversations WHERE id = :id FOR UPDATE"), {"id": 1})
    await expand_owned_citation_messages(prefix, session=session)  # expect: QRY-3/slow-work-under-lock


async def refresh(session, query, provider):
    row = (await session.execute(query.with_for_update())).scalar_one()
    if row:
        await provider.discover_models()  # expect: QRY-3/slow-work-under-lock
