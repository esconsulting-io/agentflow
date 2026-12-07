"""Mentions statement_timeout in a docstring, which is fine."""

LABEL = "lock_timeout"


async def f(session):
    async with bounded_transaction(session, TimeoutProfile.FAST_READ):
        return await session.execute(text("SELECT 1"))
