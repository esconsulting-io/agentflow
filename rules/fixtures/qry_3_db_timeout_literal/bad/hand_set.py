async def f(session):
    await session.execute(text("SET LOCAL statement_timeout = '5s'"))  # expect: QRY-3/db-timeout-literal
    await session.execute(text("SELECT set_config('lock_timeout', '2s', true)"))  # expect: QRY-3/db-timeout-literal
