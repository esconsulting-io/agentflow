"""Catalog revision selection belongs to maintenance, never an interactive read."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.registry_errors import TenantRegistryUnavailable
from framework.content_paths import resolve_base_content_roots, resolve_extension_content_roots
from framework.database.connection import get_current_tenant
from framework.extensions import extension_registry
from framework.extensions.migrations import build_migration_plan
from framework.logging.enhanced_logger import get_logger
from framework.services.agent_tool_assignment_service import session_scope

logger = get_logger()
# A crashed owner blocks the next one for at most the lease; a live owner renews
# three times per lease so one slow renewal does not cost it the ownership.
_LEASE_SECONDS = 30.0
_LEASE_RENEW_SECONDS = 10.0
# How many earlier revisions a default selection keeps serving. Each default
# selection adds one, so this also bounds the row every readiness read returns.
_DEFAULT_COMPATIBLE_REVISIONS = 8
_STATE_COLUMNS = "desired_revision, completed_revision, compatible_revisions"
_SOURCE_SUFFIXES = {".py", ".md", ".yaml", ".yml", ".json", ".j2"}


class TenantCatalogNotReady(TenantRegistryUnavailable):
    retry_after_seconds = 5

    def __init__(self):
        super().__init__(
            "Tenant catalog is not ready for this application revision; run the controlled system catalog sync.",
            tenant_key=get_current_tenant(),
            operation="require_catalog_ready",
        )


def register_catalog_modules() -> None:
    """Load the server's code composition before a maintenance owner fingerprints it.

    Extension roots must be registered before agent imports discover defaults.
    This only registers code; it neither converges tenant data nor installs a
    model-catalog snapshot.
    """
    from framework.extensions import load_configured_extensions

    load_configured_extensions()

    from framework.prompts.blocks import discover_extension_prompts

    discover_extension_prompts()

    from agents import register_agent_implementations

    register_agent_implementations()

    from framework.tools.discovery import import_internal_tool_modules, import_tool_modules

    import_internal_tool_modules()
    import_tool_modules("tools")

    from framework.toolkits.discovery import import_toolkit_modules

    import_toolkit_modules()

    from framework.extensions.contributions import extension_contribution_registry

    extension_contribution_registry.apply_client_overrides()


@lru_cache(maxsize=1)
def catalog_revision() -> str:
    """Fingerprint schema, algorithm, core source and configured content composition.

    Hashes contain no absolute checkout paths or live tenant data. Explicit
    compatible revisions are selected only by the maintenance owner.
    """
    # Provisioning can be the first caller in a fresh process, before API
    # startup loads tools. Never cache and publish that incomplete registry.
    register_catalog_modules()
    from framework.agents.agent_factory import AgentFactory
    from framework.artifacts.defaults import load_artifact_defaults
    from framework.registry import tool_registry
    from framework.skills.defaults import load_skill_defaults

    root = Path(__file__).resolve().parents[2]
    roots = [("core", root)]
    roots.extend((f"base:{i}", path) for i, path in enumerate(resolve_base_content_roots().roots))
    roots.extend((f"content:{i}", path) for i, path in enumerate(resolve_extension_content_roots().roots))
    for loaded in extension_registry.list():
        spec = importlib.util.find_spec(loaded.module_name.split(".")[0])
        if spec is None:
            raise ValueError(f"Cannot fingerprint extension {loaded.descriptor.id!r}")
        if spec.submodule_search_locations:
            roots.extend(
                (f"extension:{loaded.descriptor.id}:{i}", Path(path))
                for i, path in enumerate(spec.submodule_search_locations)
            )
        elif spec.origin:
            roots.append((f"extension:{loaded.descriptor.id}", Path(spec.origin)))
        else:
            raise ValueError(f"Cannot fingerprint extension {loaded.descriptor.id!r}")
    digest = hashlib.sha256(b"catalog-convergence:1")
    digest.update(json.dumps(expected_schema_heads(), sort_keys=True).encode())
    agent_defaults = {
        name: implementation._agent_config.model_dump(mode="json")
        for name, implementation in AgentFactory.list_implementations().items()
        if getattr(implementation, "_agent_config", None) is not None
    }
    digest.update(json.dumps(agent_defaults, sort_keys=True).encode())
    # File hashes alone cannot describe discovery controlled by environment
    # gates or skill support files with non-source suffixes.
    composition = {
        "bundled_content_packs": os.getenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "true"),
        "skills": [asdict(skill) for skill in sorted(load_skill_defaults(), key=lambda item: item.name)],
        "artifacts": [
            {"name": artifact.name, "agents": artifact.default_agents}
            for artifact in sorted(load_artifact_defaults(), key=lambda item: item.name)
        ],
        "tools": sorted(tool.name for tool in tool_registry.list_all_tools()),
    }
    digest.update(json.dumps(composition, sort_keys=True).encode())
    for label, directory in roots:
        if directory.is_file():
            paths = [directory]
        elif label == "core":
            paths = sorted(
                path
                for folder in (
                    "framework",
                    "agents",
                    "tools",
                    "prompts",
                    "artifacts",
                    "skills",
                    "knowledge_bases",
                    "mentions",
                    "entity_resolvers",
                    "content_packs",
                    "config",
                    "migrations",
                )
                for path in (directory / folder).rglob("*")
            )
        else:
            paths = sorted(directory.rglob("*"))
        for path in paths:
            relative = path.name if directory.is_file() else path.relative_to(directory).as_posix()
            parts = Path(relative).parts
            if any(part.startswith(".") or part == "__pycache__" for part in parts):
                continue
            if label == "core" and parts[0] not in {
                "framework",
                "agents",
                "tools",
                "prompts",
                "artifacts",
                "skills",
                "knowledge_bases",
                "mentions",
                "entity_resolvers",
                "content_packs",
                "config",
                "migrations",
            }:
                continue
            if path.is_file() and path.suffix in _SOURCE_SUFFIXES:
                digest.update(f"{label}:{relative}\0".encode())
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def expected_schema_heads() -> dict[str, str]:
    return {target.target_id: target.head for target in build_migration_plan().targets}


async def require_catalog_ready(db: Any, *, session: AsyncSession | None = None) -> None:
    async with session_scope(db, session) as scoped:
        # Call before dependent catalog reads. A selected revision may change
        # concurrently; one snapshot must contain both readiness and data.
        await scoped.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        row = (
            (
                await scoped.execute(
                    text(
                        "SELECT desired_revision, completed_revision, compatible_revisions "
                        "FROM system_catalog_state WHERE id = 1"
                    )
                )
            )
            .mappings()
            .first()
        )
    if row is None or not _may_serve(row, catalog_revision()):
        raise TenantCatalogNotReady()


class CatalogConvergenceLeaseLost(RuntimeError):
    """This owner could not keep its lease; another owner may converge now."""


class _ConvergenceLease:
    """Truthy handle of the one converger; its token fences publication."""

    def __init__(self) -> None:
        self.token = uuid4().hex
        self.lost = False


async def _control(db: Any, statement: str, params: dict[str, Any] | None = None) -> Any:
    """Run one control statement in its own short committed transaction.

    No state outlives the statement on its connection, so the control plane is
    equally correct on a direct connection and behind transaction pooling.
    """
    async with db.async_session_factory() as session:
        result = await session.execute(text(statement), params or {})
        outcome = result.mappings().first() if result.returns_rows else result.rowcount
        await session.commit()
        return outcome


def _may_serve(state: Any, revision: str) -> bool:
    """The readiness rule: the completed revision and the ones kept compatible with it.

    ``completed_revision`` is the last revision whose convergence was published
    and not withdrawn. A default selection leaves it in place while the selected
    revision converges, so the replicas that were serving keep serving through
    the sync and through a failed one; the selected revision joins them only
    when its owner publishes. A strict or explicit selection withdraws it, and
    then nothing serves until publication.
    """
    completed = state["completed_revision"]
    return completed is not None and (revision == completed or revision in state["compatible_revisions"])


def _already_served(state: Any, revision: str) -> bool:
    """Whether a non-selecting owner has nothing to converge; refuse a fenced revision."""
    if state["desired_revision"] == revision:
        return state["completed_revision"] == revision
    if _may_serve(state, revision):
        return True
    raise TenantCatalogNotReady()


def _previously_completed(state: Any, revision: str) -> tuple[str, ...]:
    """The revisions whose replicas were allowed to serve before this selection.

    A selection over a completed revision keeps that revision and the ones it
    already kept, newest first: a rollout that never replaced the older
    replicas (crash loop, rollback, superseded by the next release) must not
    fence the replicas that are actually serving. Reselecting the completed
    revision, or selecting over a state in which nothing is completed, leaves
    the list unchanged. The list is bounded; strict selection clears it.

    The selected revision is part of the result only when it was itself being
    served as a kept revision (a rollback to an earlier image): its replicas
    keep serving while it converges. Publication removes it again.
    """
    previous = state["completed_revision"]
    served = state["compatible_revisions"]
    kept = [other for other in served if other not in (previous, revision)]
    if previous is None or previous == revision:
        return tuple(kept)
    kept = [previous, *kept][:_DEFAULT_COMPATIBLE_REVISIONS]
    return tuple([*kept, revision] if revision in served else kept)


async def _keep_lease(db: Any, lease: _ConvergenceLease, holder: asyncio.Task, held_until: float) -> None:
    """Renew the lease; stop the holder before another owner may take over."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(_LEASE_RENEW_SECONDS)
        asked = loop.time()
        try:
            renewed = await asyncio.wait_for(
                _control(
                    db,
                    "UPDATE system_catalog_state "
                    "SET lease_expires_at = CURRENT_TIMESTAMP + make_interval(secs => :seconds) "
                    "WHERE id = 1 AND lease_owner = :owner",
                    {"seconds": _LEASE_SECONDS, "owner": lease.token},
                ),
                timeout=_LEASE_RENEW_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001
            # Any failure counts, also a driver error raised while connecting
            # that SQLAlchemy does not wrap: this task must never end without
            # stopping the holder. The lease is still ours until its expiry,
            # so retry while another attempt fits before it.
            logger.warning(f"Catalog convergence lease renewal failed: {type(exc).__name__}")
            if loop.time() + _LEASE_RENEW_SECONDS < held_until:
                continue
        else:
            if renewed == 1:
                held_until = asked + _LEASE_SECONDS
                continue
        lease.lost = True
        holder.cancel()
        return


@asynccontextmanager
async def catalog_convergence(db: Any, *, select_revision: bool, compatible_revisions: tuple[str, ...] | None = None):
    """One controlled converger, with short committed phase transactions.

    Selecting without a compatibility list keeps the previously completed
    revision, and the revisions it kept, compatible, so replicas of earlier
    images keep serving and can restart during a rolling deploy. That selection
    also leaves the previous completion in place: those replicas serve while
    the selected revision converges, and keep serving if the sync fails or
    dies. An explicit list, including the empty strict one, is selected exactly
    and withdraws completion, so nothing serves until this owner publishes.

    Ownership is a lease on the ``system_catalog_state`` row: an owner token
    and an expiry on the database clock, taken by one compare-and-set
    statement, renewed while convergence runs and released on exit. It keeps no
    session state, so it holds under PgBouncer transaction pooling, and no
    connection or transaction stays open across the convergence job. A crashed
    owner is replaced only after its lease expires; an owner that cannot renew
    is cancelled before that, and publication is fenced by the owner token.
    Yields ``False`` when another owner holds the lease, ``None`` when there is
    nothing to converge, and the lease when the caller must converge.
    Bootstrap performs catalog/DB work only; graph/provider execution follows
    after this lease is released.
    """
    revision = catalog_revision()
    state = await _control(
        db,
        f"SELECT {_STATE_COLUMNS}, COALESCE(lease_expires_at > CURRENT_TIMESTAMP, false) AS leased "
        "FROM system_catalog_state WHERE id = 1",
    )
    # A replica the row already lets serve has nothing to converge and does not
    # wait for a sync of another revision that is running under the lease.
    if not select_revision and state is not None and _may_serve(state, revision) and _already_served(state, revision):
        yield None
        return
    if state is not None and state["leased"]:
        yield False
        return
    if not select_revision and state is not None and _already_served(state, revision):
        yield None
        return
    async with db.async_session_factory() as session:
        for target in build_migration_plan().targets:
            # Schema identifiers are validated/derived by MigrationTarget.
            schema = f'"{target.version_table_schema}".' if target.version_table_schema else ""
            actual = (await session.execute(text(f"SELECT version_num FROM {schema}alembic_version"))).scalars().all()
            if actual != [target.head]:
                raise RuntimeError(f"Catalog convergence requires current migrations for {target.target_id!r}")
    lease = _ConvergenceLease()
    held_until = asyncio.get_running_loop().time() + _LEASE_SECONDS
    # Whether the row may carry this owner's token; only then is a release due.
    may_hold = True
    # Compare-and-set: the row is taken only when no unexpired lease exists.
    # A first owner creates the row with its own revision, as before.
    claim = asyncio.ensure_future(
        _control(
            db,
            "INSERT INTO system_catalog_state AS current (id, desired_revision, lease_owner, lease_expires_at) "
            "VALUES (1, :revision, :owner, CURRENT_TIMESTAMP + make_interval(secs => :seconds)) "
            "ON CONFLICT (id) DO UPDATE SET lease_owner = EXCLUDED.lease_owner, "
            "lease_expires_at = EXCLUDED.lease_expires_at "
            "WHERE current.lease_expires_at IS NULL OR current.lease_expires_at <= CURRENT_TIMESTAMP "
            f"RETURNING {_STATE_COLUMNS}",
            {"revision": revision, "owner": lease.token, "seconds": _LEASE_SECONDS},
        )
    )
    try:
        try:
            state = await asyncio.shield(claim)
        except asyncio.CancelledError:
            # The server may commit a claim whose caller was cancelled. Let
            # the statement end so the release below finds what it wrote.
            await asyncio.wait({claim})
            if not claim.cancelled():
                claim.exception()
            raise
        if state is None:
            may_hold = False
            yield False
            return
        # Another owner may have finished between the read and the claim.
        if not select_revision and _already_served(state, revision):
            yield None
            return
        if select_revision:
            # A default selection keeps the previous completion: the replicas
            # that were serving stay ready until this owner publishes, and
            # after a failed sync. A strict or explicit selection withdraws it.
            withdraw = compatible_revisions is not None
            if compatible_revisions is None:
                compatible_revisions = _previously_completed(state, revision)
            selected = await _control(
                db,
                "UPDATE system_catalog_state SET desired_revision = :revision, "
                "completed_revision = CASE WHEN :withdraw THEN NULL ELSE completed_revision END, "
                "completed_at = CASE WHEN :withdraw THEN NULL ELSE completed_at END, "
                "compatible_revisions = CAST(:compatible AS jsonb) "
                "WHERE id = 1 AND lease_owner = :owner",
                {
                    "revision": revision,
                    "withdraw": withdraw,
                    "compatible": json.dumps(compatible_revisions),
                    "owner": lease.token,
                },
            )
            if selected != 1:
                raise CatalogConvergenceLeaseLost("Catalog convergence lease was lost before revision selection")
        holder = asyncio.current_task()
        renewal = asyncio.create_task(_keep_lease(db, lease, holder, held_until))
        try:
            yield lease
        finally:
            renewal.cancel()
            # The renewal's cancellation of this task is an internal signal;
            # a cancellation requested by anyone else still propagates.
            if lease.lost and holder.uncancel() == 0:
                raise CatalogConvergenceLeaseLost("Catalog convergence lease could not be renewed") from None
    finally:
        try:
            if may_hold:
                await _control(
                    db,
                    "UPDATE system_catalog_state SET lease_owner = NULL, lease_expires_at = NULL "
                    "WHERE id = 1 AND lease_owner = :owner",
                    {"owner": lease.token},
                )
        except Exception as exc:  # noqa: BLE001
            # The lease expires on its own; never mask the convergence outcome,
            # whatever the driver raises.
            logger.warning(f"Catalog convergence lease release failed: {type(exc).__name__}")


async def publish_catalog_ready(db: Any, lease: _ConvergenceLease) -> None:
    published = await _control(
        db,
        "UPDATE system_catalog_state SET completed_revision = :revision, schema_heads = CAST(:heads AS jsonb), "
        "completed_at = CURRENT_TIMESTAMP, compatible_revisions = compatible_revisions - CAST(:revision AS text) "
        "WHERE id = 1 AND desired_revision = :revision AND lease_owner = :owner",
        {"revision": catalog_revision(), "heads": json.dumps(expected_schema_heads()), "owner": lease.token},
    )
    if published != 1:
        raise RuntimeError("Selected catalog revision or its convergence owner changed before readiness publication")
