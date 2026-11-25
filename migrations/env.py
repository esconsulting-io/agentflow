"""Alembic environment configuration for AgentFlow database migrations."""

from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool

from migrations.schema_contract import (
    comparison_options,
    get_database_url,
    load_target_metadata,
    process_revision_directives,
    project_root,
)
from migrations.shared_alpha import reconciled_steps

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


def run_migrations_offline() -> None:
    url = get_database_url(config)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        process_revision_directives=process_revision_directives,
        **comparison_options(),
    )
    options = dict(context.get_context().opts)
    options["fn"] = reconciled_steps(options["fn"])
    context.configure(url=url, **options)

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(
        get_database_url(config),
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            process_revision_directives=process_revision_directives,
            **comparison_options(),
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
