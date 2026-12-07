from sqlalchemy import text


async def ensure_schema(session, metadata, engine):
    await session.execute(text("CREATE INDEX IF NOT EXISTS ix_runs_created ON runs (created_at)"))  # expect: AF-2/runtime-ddl
    await session.execute(text("alter table runs add column note text"))  # expect: AF-2/runtime-ddl
    metadata.create_all(engine)  # expect: AF-2/runtime-ddl
