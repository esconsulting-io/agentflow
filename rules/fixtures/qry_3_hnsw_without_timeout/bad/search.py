async def search(session):  # expect: QRY-3/hnsw-without-timeout
    await session.execute(text("SET LOCAL hnsw.ef_search = 100"))


async def search_bound_values(conn, ef: int):  # expect: QRY-3/hnsw-without-timeout
    await conn.execute("SELECT set_config('hnsw.ef_search', $1, true)", str(ef))
