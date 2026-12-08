import sqlalchemy as sa
from sqlalchemy import text


async def set_timeout(session, timeout_ms: int):
    await session.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))  # expect: QRY-5/formatted-sql


async def drop(session, table: str):
    await session.execute(sa.text("DROP TABLE " + table))  # expect: QRY-5/formatted-sql


async def lock(session, key: str):
    statement = f"SELECT pg_advisory_xact_lock(hashtext('{key}'))"
    await session.execute(text(statement))  # expect: QRY-5/formatted-sql


async def filtered(session, column: str, base_sql: str):
    sql = base_sql
    sql += f" AND {column} IS NOT NULL"
    await session.execute(text(sql))  # expect: QRY-5/formatted-sql


async def grant(connection, role: str):
    await connection.exec_driver_sql("GRANT SELECT ON agents TO %s" % role)  # expect: QRY-5/formatted-sql


async def search(conn, ef: int):
    await conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")  # expect: QRY-5/formatted-sql


async def database_size(conn, name: str):
    return await conn.fetchval("SELECT pg_database_size('{}')".format(name))  # expect: QRY-5/formatted-sql
