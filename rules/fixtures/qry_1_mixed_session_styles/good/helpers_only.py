async def load(db, row_id, *, session=None):
    async with session_scope(db, session) as s:
        return await s.get(row_id)


async def save(db, row, *, session=None):
    async with write_scope(db, session) as s:
        s.add(row)


async def load_tenant(row_id, *, session=None):
    async with tenant_session_scope(session) as s:
        return await s.get(row_id)


async def save_tenant(row, *, session=None):
    async with tenant_write_scope(session) as s:
        s.add(row)
