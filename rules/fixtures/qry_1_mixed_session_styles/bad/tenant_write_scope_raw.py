"""Writes through tenant_write_scope, still opens a raw session."""  # expect: QRY-1/mixed-session-styles


async def save(row, *, session=None):
    async with tenant_write_scope(session) as s:
        s.add(row)


async def load(row_id):
    async for s in get_async_session():
        return await s.get(row_id)
