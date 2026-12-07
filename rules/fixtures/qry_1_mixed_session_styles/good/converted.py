async def scoped(db, session=None):
    async with session_scope(db, session) as s:
        return s


async def also_scoped(db, agent_id, *, session=None):
    async with session_scope(db, session) as s:
        return await s.get(agent_id)
