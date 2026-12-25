# path: agentflow_core/database/tenant_registry.py
async def session(entry):
    async with entry.async_session_factory() as s:
        yield s
