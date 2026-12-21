"""Alembic environment configuration for AgentFlow database migrations."""

from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv

from agentflow_core._migration_imports import migration_imports
from agentflow_core.migrations.connection_envelope import (
    create_migration_engine,
    migration_context_options,
    offline_session_statements,
)
from agentflow_core.migrations.reconciled_history import reconciled_steps
from agentflow_core.migrations.schema_contract import (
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


def run_migrations_offline() -> None:
    url = get_database_url(config)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        process_revision_directives=process_revision_directives,
        **migration_context_options(),
        **comparison_options(),
    )
    options = dict(context.get_context().opts)
    options["fn"] = reconciled_steps(options["fn"])
    context.configure(url=url, **options)

    for statement in offline_session_statements():
        context.execute(statement)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_migration_engine(get_database_url(config))

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            process_revision_directives=process_revision_directives,
            **comparison_options(connection),
            **migration_context_options(),
        )
        options = dict(context.get_context().opts)
        options["fn"] = reconciled_steps(options["fn"])
        context.configure(connection=connection, **options)

        with context.begin_transaction():
            context.run_migrations()

    connectable.dispose()


with migration_imports():
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
