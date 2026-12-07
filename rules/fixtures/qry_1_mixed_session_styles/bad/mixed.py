"""A module half converted to session_scope."""  # expect: QRY-1/mixed-session-styles


async def scoped(db, session=None):
    async with session_scope(db, session) as s:
        return s


async def raw(db, session_id):
    async with db.async_session_factory() as s:
        return s, session_id
