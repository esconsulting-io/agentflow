async def load_agent(db, agent_id):  # expect: QRY-1/session-open
    async with db.async_session_factory() as session:
        return await session.get(agent_id)


async def load_tenant_row():  # expect: QRY-1/session-open
    async with get_async_session() as session:
        return session


async def outer(session):
    async def inner():  # expect: QRY-1/session-open
        async with db.async_session_factory() as s:
            return s

    return inner
