"""A module that converted only its writes, through write_scope."""  # expect: QRY-1/mixed-session-styles


async def save(db, row, *, session=None):
    async with write_scope(db, session) as s:
        s.add(row)


async def load(db, row_id):
    async with db.async_session_factory() as s:
        return await s.get(row_id)
