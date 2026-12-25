"""Seed and clean the first database-backed eval data set."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from agentflow_core.database.connection import close_database, tenant_context
from agentflow_core.evals.actor import eval_actor_identity
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.identity.principal import local_dev_principal_ref
from agentflow_core.wiki import (
    WikiPageExists,
    delete_wiki_page,
    get_wiki_page,
    upsert_wiki_page,
    validate_wiki_page_content,
    validate_wiki_page_path,
)

_DEFAULT_ENVIRONMENT_FILE = (
    Path(__file__).resolve().parents[2] / "agentflow_core/bundled/eval_environments" / "demo" / "ENVIRONMENT.json"
)


def _load_wiki_pages(environment_file: Path) -> dict[str, str]:
    try:
        payload = json.loads(environment_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Eval environment file was not found: {environment_file}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Eval environment file is not valid JSON: {environment_file}") from exc

    initial_state = payload.get("initial_state") if isinstance(payload, dict) else None
    raw_pages = initial_state.get("wiki_pages") if isinstance(initial_state, dict) else None
    if not isinstance(raw_pages, dict) or not raw_pages:
        raise ValueError(f"Eval environment file has no wiki_pages initial state: {environment_file}")

    pages: dict[str, str] = {}
    for raw_path, raw_page in raw_pages.items():
        if not isinstance(raw_path, str) or not isinstance(raw_page, dict):
            raise ValueError("Eval wiki page entries must be objects keyed by page path")
        content = raw_page.get("content")
        if not isinstance(content, str):
            raise ValueError(f"Eval wiki page content must be a string: {raw_path}")
        pages[validate_wiki_page_path(raw_path)] = validate_wiki_page_content(content)
    return pages


async def _seed(*, tenant: str, user_id: str, environment_file: Path) -> None:
    pages = _load_wiki_pages(environment_file)
    async with tenant_context(tenant):
        partition = PersonalScopePartition.current()
        for path, content in pages.items():
            if await get_wiki_page(user_id, path, partition=partition) is not None:
                raise RuntimeError(f"Eval data already exists for user {user_id!r} at {path!r}; run cleanup first.")
            try:
                await upsert_wiki_page(user_id, path, content, partition=partition)
            except WikiPageExists as exc:
                raise RuntimeError(f"Eval data was created concurrently for user {user_id!r} at {path!r}.") from exc
    print(f"Seeded {len(pages)} eval wiki page(s) for user {user_id!r} in tenant {tenant!r}.")


async def _cleanup(*, tenant: str, user_id: str, environment_file: Path) -> None:
    pages = _load_wiki_pages(environment_file)
    async with tenant_context(tenant):
        partition = PersonalScopePartition.current()
        for path, expected_content in pages.items():
            page = await get_wiki_page(user_id, path, partition=partition)
            if page is None:
                continue
            if page.content != expected_content:
                raise RuntimeError(
                    f"Refusing to delete changed eval page {path!r} for user {user_id!r}; inspect it first."
                )
            await delete_wiki_page(user_id, path, expected_updated_at=page.updated_at, partition=partition)
    print(f"Cleaned up eval wiki page(s) for user {user_id!r} in tenant {tenant!r}.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("seed", "cleanup"))
    parser.add_argument("--tenant", default=os.getenv("TENANT"), required=not bool(os.getenv("TENANT")))
    parser.add_argument(
        "--user-id",
        default=None,
        help=("Canonical owner user ID for the seeded data. Overrides --owner-mode when supplied."),
    )
    parser.add_argument(
        "--owner-mode",
        choices=("eval", "dev-bypass"),
        default="eval",
        help=(
            "Principal owning the seeded data when --user-id is omitted: eval uses the canonical eval actor; "
            "dev-bypass uses the local DEV_AUTH_BYPASS principal."
        ),
    )
    parser.add_argument("--environment-file", type=Path, default=_DEFAULT_ENVIRONMENT_FILE)
    return parser


def _resolve_user_id(*, user_id: str | None, owner_mode: str) -> str:
    if user_id is not None:
        return user_id
    if owner_mode == "dev-bypass":
        return local_dev_principal_ref().user_id
    return eval_actor_identity().user_id


async def _main() -> None:
    args = _build_parser().parse_args()
    user_id = _resolve_user_id(user_id=args.user_id, owner_mode=args.owner_mode)
    try:
        if args.operation == "seed":
            await _seed(tenant=args.tenant, user_id=user_id, environment_file=args.environment_file)
        else:
            await _cleanup(tenant=args.tenant, user_id=user_id, environment_file=args.environment_file)
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(_main())
