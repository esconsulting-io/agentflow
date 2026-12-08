"""Not converted yet: raw opens and no scope helper. QRY-1/session-open covers this, not mixed-session-styles."""


async def load(db, row_id):
    async with db.async_session_factory() as s:
        return await s.get(row_id)


async def load_tenant(row_id):
    async for s in get_async_session():
        return await s.get(row_id)
