"""Run graph-only commands (heads, history, revision, merge) which skip env.py."""

from alembic.config import main

from agentflow_core._migration_imports import migration_imports

if __name__ == "__main__":
    with migration_imports():
        main()
