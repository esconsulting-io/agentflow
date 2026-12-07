async def search(session):
    async with bounded_transaction(session, TimeoutProfile.DIAGNOSTIC_READ):
        await session.execute(text("SET LOCAL hnsw.ef_search = 100"))


async def search_inline(session):
    await session.execute(text("SET LOCAL statement_timeout = '5s'"))
    await session.execute(text("SET LOCAL hnsw.ef_search = 100"))
