"""Alembic environment configuration for AgentFlow database migrations."""

from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import make_url

from migrations.reconciled_history import reconciled_steps
from migrations.schema_contract import (
    comparison_options,
    get_database_url,
    load_target_metadata,
    process_revision_directives,
    project_root,
)

project_root = project_root()
load_dotenv(dotenv_path=project_root / ".env")

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False: fileConfig defaults to True, which
    # silences every logger not listed in alembic.ini — including the
    # __main__ logger in scripts/db_migrate.py. That hid the real error
    # when the post-migration code-sync / verify steps failed.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = load_target_metadata()


def _migration_timeouts() -> tuple[int, int]:
    from config.settings import settings

    return settings.AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS, settings.AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS


def run_migrations_offline() -> None:
    url = get_database_url(config)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transaction_per_migration=True,
        process_revision_directives=process_revision_directives,
        **comparison_options(),
    )
    options = dict(context.get_context().opts)
    options["fn"] = reconciled_steps(options["fn"])
    context.configure(url=url, **options)

    lock_seconds, statement_seconds = _migration_timeouts()
    context.execute("SET TIME ZONE 'UTC'")
    context.execute(f"SET lock_timeout = '{lock_seconds}s'")
    context.execute(f"SET statement_timeout = '{statement_seconds}s'")
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    database_url = get_database_url(config)
    existing_options = make_url(database_url).query.get("options", "")
    if not isinstance(existing_options, str):
        raise RuntimeError("Migration connection options must be one exact string")
    lock_seconds, statement_seconds = _migration_timeouts()
    # libpq startup options avoid SQLAlchemy autobegin becoming an external transaction around the whole batch.
    connection_options = (
        f"{existing_options} -c timezone=UTC -c lock_timeout={lock_seconds}s -c statement_timeout={statement_seconds}s"
    ).strip()
    connectable = create_engine(database_url, poolclass=pool.NullPool, connect_args={"options": connection_options})

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transaction_per_migration=True,
            process_revision_directives=process_revision_directives,
            **comparison_options(connection),
        )
        options = dict(context.get_context().opts)
        options["fn"] = reconciled_steps(options["fn"])
        context.configure(connection=connection, **options)

        with context.begin_transaction():
            context.run_migrations()

    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
