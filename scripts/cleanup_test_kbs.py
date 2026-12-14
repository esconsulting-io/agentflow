#!/usr/bin/env python3
"""List or delete knowledge bases — designed for cleaning up test artifacts.

Default mode lists all KBs with name, creator, created_at, chunk count, and
flags rows that look like test fixtures by name (case-insensitive token match
against ``test``, ``fixture``, ``sample``, ``demo``, ``e2e``, ``scratch``,
compact names starting with ``testkb``, plus the ``<word>KB_<hex>``
integration-test fixture shape).

Run ``--list`` first to inspect what's there. To delete, pass ``--delete
<id> [<id> ...]`` or ``--delete-flagged`` to remove every row the heuristic
flagged. Either deletion path requires ``--yes`` to skip the interactive
confirmation.

Delegates the actual cleanup to ``framework.knowledge_bases.kb_lifecycle.delete_kb_resources``
— the same helper the API endpoint uses, so this script can never drift
from production behaviour.

Usage:

    DATABASE_URL=... TENANT=... uv run python scripts/cleanup_test_kbs.py --list
    DATABASE_URL=... TENANT=... uv run python scripts/cleanup_test_kbs.py --delete <id> --yes
    DATABASE_URL=... TENANT=... uv run python scripts/cleanup_test_kbs.py --delete-flagged --yes
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import re
import sys

import sqlalchemy as sa

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# These imports require sys.path to be set above.
from framework.database.connection import get_database, set_current_tenant  # noqa: E402
from framework.knowledge_bases.kb_lifecycle import delete_kb_resources_by_identity  # noqa: E402

_TEST_NAME_KEYWORDS = {"test", "fixture", "sample", "demo", "e2e", "scratch"}
_TEST_KB_SHAPE_RE = re.compile(r"^[a-z]+kb[_-].*[0-9a-f]{6,}$", re.IGNORECASE)
_TEST_NAME_DESCRIPTION = (
    "tokens in {test, fixture, sample, demo, e2e, scratch}, compact names starting "
    "with testkb, or <word>KB_<...hex> integration-test names"
)


def _looks_like_test_kb_name(name: str | None) -> bool:
    if not name:
        return False

    normalized = re.sub(r"[^a-z0-9]+", " ", name.lower())
    tokens = set(normalized.split())
    if tokens.intersection(_TEST_NAME_KEYWORDS):
        return True

    compact = re.sub(r"[^a-z0-9]+", "", name.lower())
    if compact.startswith("testkb"):
        return True

    return bool(_TEST_KB_SHAPE_RE.search(name))


async def _list_kbs() -> list[dict]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT k.id::text, k.name, k.created_at, k.created_by_user_id, "
                "  COALESCE(d.chunk_count, 0) AS chunk_count, "
                "  COALESCE(a.agent_count, 0) AS agent_count "
                "FROM knowledge_bases k "
                "LEFT JOIN ("
                "  SELECT kb_id::text AS kb_id, COUNT(*) AS chunk_count "
                "  FROM kb_documents GROUP BY kb_id"
                ") d ON d.kb_id = k.id::text "
                "LEFT JOIN ("
                "  SELECT knowledge_base_id::text AS kb_id, COUNT(*) AS agent_count "
                "  FROM agent_knowledge_bases WHERE archived_at IS NULL GROUP BY knowledge_base_id"
                ") a ON a.kb_id = k.id::text "
                "ORDER BY k.created_at ASC"
            )
        )
        rows = result.all()
    return [
        {
            "id": row[0],
            "name": row[1],
            "created_at": row[2],
            "created_by": row[3] or "(unknown)",
            "chunks": row[4],
            "agents": row[5],
            "looks_like_test": _looks_like_test_kb_name(row[1]),
        }
        for row in rows
    ]


def _format_row(kb: dict) -> str:
    flag = "🧪" if kb["looks_like_test"] else "  "
    return (
        f"{flag} {kb['id']}  {kb['created_at']:%Y-%m-%d}  "
        f"chunks={kb['chunks']:>4}  agents={kb['agents']:>2}  "
        f"by={kb['created_by'][:24]:<24}  {kb['name']}"
    )


async def _delete_kb(kb_id: str, *, kb_name: str | None = None) -> bool:
    """Delegate to the shared lifecycle helper used by the API endpoint.

    Identity-based teardown also handles inactive or retired rows that the
    active-only ``KnowledgeBase.load_from_database`` path cannot load.
    """
    name = kb_name or kb_id
    result = await delete_kb_resources_by_identity(kb_id=kb_id, kb_name=name)
    if not result.verified:
        failed = [f"{o.resource}:{o.status}" for o in result.outcomes if o.status not in {"deleted", "absent"}]
        print(f"  ! {kb_id}: partial cleanup ({', '.join(failed)})")
        return False
    print(f"  ✓ {kb_id}: deleted '{name}'")
    return True


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List KBs and exit (default)")
    parser.add_argument("--delete", nargs="+", metavar="ID", help="Delete KBs by id(s)")
    parser.add_argument(
        "--delete-flagged",
        action="store_true",
        help="Delete every KB the heuristic flags as a test fixture",
    )
    parser.add_argument(
        "--tenant",
        default=os.getenv("TENANT"),
        help="Tenant name (defaults to $TENANT). Required so S3 cleanup and prompt-block "
        "cache invalidation actually run — without it those steps silently no-op.",
    )
    parser.add_argument("--yes", action="store_true", help="Skip the interactive confirmation prompt")
    args = parser.parse_args()

    if not args.tenant:
        print("error: --tenant is required (or set TENANT env var)", file=sys.stderr)
        return 2
    set_current_tenant(args.tenant)

    kbs = await _list_kbs()
    print(f"Found {len(kbs)} knowledge base(s).\n")
    print("flag id                                    created     stats          owner                     name")
    print("-" * 130)
    for kb in kbs:
        print(_format_row(kb))
    flagged_ids = [kb["id"] for kb in kbs if kb["looks_like_test"]]
    print(f"\n{len(flagged_ids)} KB(s) flagged by name heuristic ({_TEST_NAME_DESCRIPTION}).")

    if not args.delete and not args.delete_flagged:
        return 0

    targets = list(args.delete or [])
    if args.delete_flagged:
        targets.extend(flagged_ids)
    targets = sorted(set(targets))
    if not targets:
        print("\nNothing to delete.")
        return 0

    print(f"\nAbout to delete {len(targets)} KB(s):")
    by_id = {kb["id"]: kb for kb in kbs}
    for kid in targets:
        kb = by_id.get(kid)
        if kb is None:
            print(f"  ? {kid}: not in current listing")
        else:
            print(f"  - {kid}  '{kb['name']}'  (chunks={kb['chunks']}, agents={kb['agents']})")

    if not args.yes:
        confirm = input("\nProceed? Type 'yes' to confirm: ").strip().lower()
        if confirm != "yes":
            print("Aborted.")
            return 1

    print()
    deleted = 0
    for kid in targets:
        listed = by_id.get(kid)
        deleted += await _delete_kb(kid, kb_name=listed["name"] if listed else None)
    print(f"\nDone. Deleted {deleted} of {len(targets)} KB(s).")
    return 0 if deleted == len(targets) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
