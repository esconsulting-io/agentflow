from sqlalchemy import text


async def set_timeout(session, timeout_ms: int):
    # Values bind; SET takes no bind, so use set_config with a parameter.
    await session.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(timeout_ms)})


async def plain(session):
    await session.execute(text(f"SELECT 1"))  # an f-string without a field is a literal


async def owned_by_s608(session, user_id: str):
    # SELECT .. FROM text is ruff S608's; this rule does not count it a second time.
    await session.execute(text(f"SELECT id FROM agents WHERE owner = '{user_id}'"))  # noqa: S608


async def passed_through(session, statement):
    await session.execute(text(statement))  # nothing is formatted here

