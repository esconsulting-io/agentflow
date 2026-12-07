async def load_agent(db, agent_id, *, session=None):
    async with session_scope(db, session) as scoped:
        return await scoped.get(agent_id)


async def legacy_param_name(db, db_session):
    async with db.async_session_factory() as session:
        return session, db_session


@router.get("/agents/{agent_id}")
async def get_agent_route(agent_id: str):
    async with get_async_session() as session:
        return await load_agent(db, agent_id, session=session)
