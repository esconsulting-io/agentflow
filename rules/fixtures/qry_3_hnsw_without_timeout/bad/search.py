async def search(session):  # expect: QRY-3/hnsw-without-timeout
    await session.execute(text("SET LOCAL hnsw.ef_search = 100"))
