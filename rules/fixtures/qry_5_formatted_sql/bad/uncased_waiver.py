from sqlalchemy import text


async def analyze(session, table: str):
    # allow[QRY-5/formatted-sql]: table is internal
    await session.execute(text(f"ANALYZE {table}"))  # expect: QRY-5/formatted-sql-waived
