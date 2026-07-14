#!/usr/bin/env python3
"""Materialize legacy agent prompts into Prompt Builder blocks for one tenant.

This is the bulk, tenant-scoped counterpart to the per-agent
``POST /api/v1/agent/{id}/prompts/import-legacy`` endpoint. It enumerates every
``prompt_authority == 'legacy'`` agent in the tenant and runs the exact same
tested transition — ``PromptAuthorityService.import_legacy`` — for each one. It
does NOT re-derive any composition, block-creation, disposition, or block-id
projection logic; the service is the single materialization path, so this runner
and the endpoint stay byte-for-byte identical.

The import is idempotent: ``import_legacy`` no-ops for agents already at
``prompt_authority == 'blocks'``, and the enumeration only selects ``legacy``
agents, so re-running the script (including after a partial run) is safe.

Run this across every tenant. Once all tenants are on blocks authority you deploy
the teardown migration that drops the now-empty ``agents.system_prompt`` /
``agents.custom_instructions`` columns. That deploy restarts the process, which
rebuilds the agent registry from the DB, so there is no manual registry
invalidation to do here — the endpoint's per-import cache invalidation already
runs inside ``import_legacy``.

Usage:
  DATABASE_URL=postgresql+asyncpg://... TENANT=syncly \\
      uv run python scripts/import_legacy_prompts.py --apply
"""

import argparse
import asyncio
import os
from pathlib import Path
import sys

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.endpoints.shared import get_agent_registry, set_agent_registry
from framework.bootstrap.startup import get_application
from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import Agent, PromptConfig
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.errors import PromptBlockContractError
from framework.services.prompt_authority_service import (
    PromptAuthorityService,
    PromptAuthorityTransitionError,
)

# import_legacy stamps this actor on every created block and disposition row, so
# the audit trail attributes the bulk backfill to the migration rather than to a
# human admin. import_legacy requires a non-empty actor_user_id.
ACTOR_USER_ID = "system:legacy-prompt-import"

# The exact failure modes the endpoint maps to a 409/404. Bare Exception is left
# uncaught on purpose so an unexpected fault crashes the run loudly.
_IMPORT_FAILURES = (PromptAuthorityTransitionError, PromptBlockContractError, LookupError, IntegrityError)


async def _bootstrap_registry() -> None:
    """Populate the content registries and the DB-backed agent registry.

    Mirrors ``scripts/inspect_agent.py``'s discovery bootstrap (prompt/skill/
    tool/toolkit imports so the prompt-block catalog is complete) and then wires
    the same database-backed registry the API uses at startup, so
    ``get_agent_registry().get_agent_by_id(...)`` resolves each agent's runtime
    role exactly as the endpoint does.
    """
    import framework.prompts  # noqa: F401
    import framework.skills  # noqa: F401
    from framework.toolkits.discovery import import_toolkit_modules
    from framework.tools.discovery import import_tool_modules

    import_tool_modules("tools")
    import_toolkit_modules()

    application = await get_application()
    set_agent_registry(application.registry)


async def _legacy_agents() -> list[Agent]:
    """Every active legacy-authority agent for the current tenant, ordered by id."""
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(Agent)
                    .where(Agent.prompt_authority == "legacy", Agent.is_active.is_(True))
                    .order_by(Agent.id.asc())
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _resolve_runtime_role(agent_id: str) -> str | None:
    """Resolve the runtime agent's execution role, failing loudly when it can't.

    The endpoint feeds ``role=validate_agent_execution_role(agent.role)`` where
    ``agent`` is the runtime registry agent; this reproduces that exactly. A
    legacy agent id that the registry cannot build is a fail-loud condition, not
    a silent ``role=None``.
    """
    runtime_agent = await get_agent_registry().get_agent_by_id(agent_id)
    if runtime_agent is None:
        raise LookupError(f"runtime agent could not be resolved from the registry for agent_id={agent_id!r}")
    return validate_agent_execution_role(runtime_agent.role)


async def _import_agent(agent: Agent) -> str:
    """Import one legacy agent via the tested service; classify the outcome.

    Returns ``"imported"`` when this call flipped the agent to blocks authority,
    or ``"already_blocks"`` when a concurrent writer flipped it first (the
    service no-ops). Raises the ``_IMPORT_FAILURES`` types on a real conflict.
    """
    before = await PromptAuthorityService.get_status(agent.id)
    role = await _resolve_runtime_role(agent.id)
    await PromptAuthorityService.import_legacy(agent.id, actor_user_id=ACTOR_USER_ID, role=role)
    return "already_blocks" if before["prompt_authority"] == "blocks" else "imported"


async def run(apply: bool) -> int:
    """Import (or, in dry-run, summarize) every legacy agent for the tenant."""
    legacy_agents = await _legacy_agents()

    if not apply:
        db = await get_database()
        with_system_prompt = 0
        with_custom_instructions = 0
        with_prompt_configs = 0
        async with db.async_session_factory() as session:
            for agent in legacy_agents:
                if agent.system_prompt is not None:
                    with_system_prompt += 1
                if agent.custom_instructions is not None:
                    with_custom_instructions += 1
                config_count = (
                    await session.execute(
                        select(func.count()).select_from(PromptConfig).where(PromptConfig.agent_id == agent.id)
                    )
                ).scalar_one()
                if config_count:
                    with_prompt_configs += 1
        print(f"legacy_agents={len(legacy_agents)}")
        print(f"with_system_prompt={with_system_prompt}")
        print(f"with_custom_instructions={with_custom_instructions}")
        print(f"with_prompt_configs={with_prompt_configs}")
        print("dry_run=true (pass --apply to materialize)")
        return 0

    imported = 0
    already_blocks = 0
    failures: list[str] = []
    for agent in legacy_agents:
        try:
            outcome = await _import_agent(agent)
        except _IMPORT_FAILURES as exc:
            print(f"FAILED agent_id={agent.id} error={exc}")
            failures.append(agent.id)
            continue
        if outcome == "already_blocks":
            already_blocks += 1
        else:
            imported += 1
            print(f"imported agent_id={agent.id} name={agent.name}")

    print(f"imported={imported} already_blocks={already_blocks} failed={len(failures)}")
    return 1 if failures else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Materialize legacy prompts (otherwise dry-run summary)")
    args = parser.parse_args()

    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL not set — abort.")
        raise SystemExit(1)
    tenant = os.getenv("TENANT")
    if not tenant:
        print("TENANT not set — abort.")
        raise SystemExit(1)

    async def _main() -> int:
        # Build the content + agent registries once, then scope every query and
        # registry lookup to the tenant so role resolution and the import match
        # what the API does at runtime.
        await _bootstrap_registry()
        async with tenant_context(tenant):
            set_tenant_context(tenant)
            return await run(apply=args.apply)

    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
