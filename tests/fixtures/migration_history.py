"""Databases at an old migration revision, for tests that upgrade data a previous release wrote.

Replaying the plan from an empty database costs seconds, nearly all of it in the revisions before ``CHECKPOINT``.
``database_history`` replays those once per pytest run, when the first test needs them; each test then gets its own
copy, upgraded with Alembic from the checkpoint to the revision it starts from. Alembic also runs every revision after
that, so a test still proves the real upgrade of the rows it wrote.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
import fcntl
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import sqlalchemy as sa

from tests.fixtures.session_database import SHARED_HISTORY_ENV, history_lock, record_provisioned_database

# The oldest revision a test here starts from. A test of an older one lowers it.
CHECKPOINT = "0326_slack_workspace_access"

DatabaseAt = Callable[[str], AbstractContextManager[tuple[Config, sa.Engine]]]


@contextmanager
def database_history() -> Iterator[DatabaseAt]:
    """Yield ``database_at(revision)``, which gives the Alembic config and engine of a new database at ``revision``."""
    server = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    admin = sa.create_engine(server, isolation_level="AUTOCOMMIT")
    # Under pytest-xdist the workers share one checkpoint, which the controller drops.
    shared = os.environ.get(SHARED_HISTORY_ENV)
    checkpoint = shared or f"migration-history-{uuid4().hex[:12]}"
    ready = False

    def execute(statement: str) -> None:
        with admin.connect() as connection:
            connection.exec_driver_sql(statement)

    def drop(database: str) -> None:
        execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')

    def create(database: str, template: str, revision: str) -> Config:
        """Create ``database`` as a copy of ``template`` upgraded to ``revision``; drop it if that fails."""
        config = Config("alembic.ini")
        config.attributes["database_url"] = server.set(database=database).render_as_string(hide_password=False)
        execute(f'CREATE DATABASE "{database}" TEMPLATE "{template}"')
        try:
            record_provisioned_database(database)
            command.upgrade(config, revision)
        except BaseException:
            drop(database)
            raise
        return config

    def build_shared_checkpoint() -> None:
        with history_lock(checkpoint).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with admin.connect() as connection:
                built = connection.execute(
                    sa.text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": checkpoint}
                ).scalar()
            if not built:
                create(checkpoint, "template1", CHECKPOINT)

    @contextmanager
    def database_at(revision: str) -> Iterator[tuple[Config, sa.Engine]]:
        nonlocal ready
        if not ready:
            if shared:
                build_shared_checkpoint()
            else:
                create(checkpoint, "template1", CHECKPOINT)
            ready = True
        database = f"migration-test-{uuid4().hex[:12]}"
        config = create(database, checkpoint, revision)
        engine = sa.create_engine(server.set(database=database))
        try:
            yield config, engine
        finally:
            engine.dispose()
            drop(database)

    try:
        yield database_at
    finally:
        if not shared:
            drop(checkpoint)
        admin.dispose()
