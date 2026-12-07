async def boundary(db):
    async with db.async_session_factory() as s:
        return s
