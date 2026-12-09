"""Step a local development database back one revision (`make db-downgrade`), within the downgrade policy.

docs/compatibility.md is the policy: deployed databases only go forward, and a rollback is a redeploy of a previous
version on the current schema. Downgrades exist for development and tests only.

Revisions above the migration lint watermark (rules/mig_migration_lint.py) have a real inverse or raise
``IrreversibleMigration``. Revisions at or below it are frozen history whose ``downgrade()`` may silently do nothing,
so stepping one of them back is refused unless ``--force`` (``make db-downgrade FORCE=1``) says the database is
disposable.

    python scripts/db_downgrade.py            # downgrade by one revision
    python scripts/db_downgrade.py --force    # also when the current revision is frozen history
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.runtime.migration import MigrationContext  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import create_engine, pool  # noqa: E402

from migrations.schema_contract import get_database_url  # noqa: E402
from rules.mig_migration_lint import WATERMARK  # noqa: E402

_NUMBER = re.compile(r"^(\d{4})_")
POLICY = (
    "Development only. Deployed databases never downgrade (docs/compatibility.md): roll back by redeploying a "
    "previous version on the current schema, or restore a pre-upgrade backup."
)


def frozen_heads(heads: tuple[str, ...]) -> list[str]:
    """The current revisions at or below the watermark, whose downgrade is not checked to be a real inverse."""
    frozen = []
    for head in heads:
        match = _NUMBER.match(head)
        if match is None or int(match.group(1)) <= WATERMARK:
            frozen.append(head)
    return frozen


def current_heads(config: Config) -> tuple[str, ...]:
    engine = create_engine(get_database_url(config), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            return MigrationContext.configure(connection).get_current_heads()
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--force", action="store_true", help="also step back frozen history (revisions at or below the watermark)"
    )
    args = parser.parse_args(argv)

    load_dotenv(dotenv_path=_ROOT / ".env")
    config = Config(str(_ROOT / "alembic.ini"))
    print(POLICY, flush=True)
    heads = current_heads(config)
    if not heads:
        print("The database has no applied revision; nothing to downgrade.")
        return 1
    frozen = frozen_heads(heads)
    if frozen and not args.force:
        print(
            f"Refused: {', '.join(frozen)} is at or below the migration lint watermark {WATERMARK:04d}. Its "
            "downgrade() is not checked to be a real inverse and may silently leave the schema in place. "
            "Rerun with FORCE=1 only on a disposable database."
        )
        return 2
    command.downgrade(config, "-1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
