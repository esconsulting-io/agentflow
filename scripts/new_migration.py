#!/usr/bin/env python3
"""
Create Alembic migrations with the repo's numbered revision ID convention.

Revision IDs and file names are ``NNNN_<slug>`` (e.g. ``0453_resource_author``). Alembic does not
auto-increment that format by itself, so this helper:
- Finds the single Alembic head and numbers the new revision after it
- Creates it with `alembic revision --rev-id NNNN_<slug> --head <head> -m "<message>"`, so the file name is the
  revision id (rule MIG-2/naming in rules/mig_migration_lint.py enforces both above the watermark)

Usage:
  uv run python scripts/new_migration.py "rename artifact types"
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

from agentflow_core._migration_imports import migration_imports

ROOT = Path(__file__).resolve().parents[1]
VERSIONS_DIR = ROOT / "agentflow_core" / "migrations" / "versions"


def _slugify(message: str) -> str:
    msg = (message or "").strip().lower()
    # Replace non-alphanumerics with underscores, collapse repeats.
    msg = re.sub(r"[^a-z0-9]+", "_", msg)
    msg = re.sub(r"_+", "_", msg).strip("_")
    return msg or "migration"


@migration_imports()
def _single_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_heads()
    if len(heads) != 1:
        raise SystemExit(f"expected one Alembic head, found {sorted(heads)}; merge them first (make db-heads)")
    return heads[0]


def _next_revision_prefix(head: str) -> str:
    match = re.match(r"^(\d{4})_", head)
    if match is None:
        raise SystemExit(f"head revision {head!r} does not start with a 4-digit number")
    taken = {path.stem[:4] for path in VERSIONS_DIR.glob("*.py")}
    number = int(match.group(1)) + 1
    while f"{number:04d}" in taken:
        number += 1
    return f"{number:04d}"


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="new_migration.py",
        description="Create an Alembic migration with numbered revision ID (NNNN_slug).",
    )
    parser.add_argument("message", nargs="+", help='Migration message, e.g. "add artifacts table"')
    args = parser.parse_args()

    message = " ".join(args.message).strip()
    slug = _slugify(message)
    head = _single_head()
    prefix = _next_revision_prefix(head)
    rev_id = f"{prefix}_{slug}"

    cmd = [sys.executable, "-m", "scripts.alembic_cli", "revision", "--rev-id", rev_id, "--head", head, "-m", message]
    print(f"Creating migration: {rev_id}")
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode == 0:
        print("When the revision is final, record it: uv run python scripts/check_migration_lock.py --update")
    return int(result.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
