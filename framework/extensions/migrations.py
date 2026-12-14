"""Core-owned planning and execution for independent extension migrations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from alembic import command
from alembic.config import Config
from alembic.script import Script, ScriptDirectory
from alembic.script.revision import ResolutionError
from alembic.util import CommandError

from config.settings import settings as config_settings
from framework.content_sources.descriptors import _KEBAB_NAME_RE
from framework.content_sources.registry import ExtensionLoadError
from framework.extensions.discovery import discover_extensions

_CORE_TARGET_ID = "core"
_SCHEMA_PREFIX = "agentflow_ext_"
_SCHEMA_DIGEST_LENGTH = 49
_REVISION_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ExtensionMigrationError(RuntimeError):
    """Raised when an extension migration lineage is malformed or unsafe."""


@dataclass(frozen=True, slots=True)
class MigrationTarget:
    """One independently versioned Alembic lineage in migration order."""

    target_id: str
    head: str
    versions_root: Path | None = None
    version_table_schema: str | None = None
    known_revisions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.target_id, str) or not _KEBAB_NAME_RE.fullmatch(self.target_id):
            raise ExtensionMigrationError("migration target_id must be lowercase kebab-case")
        if not isinstance(self.head, str) or not self.head:
            raise ExtensionMigrationError("migration target head must be a non-empty string")
        if self.target_id == _CORE_TARGET_ID:
            if self.versions_root is not None or self.version_table_schema is not None:
                raise ExtensionMigrationError("core migration target cannot define extension lineage fields")
            return
        if not isinstance(self.versions_root, Path) or not self.versions_root.is_absolute():
            raise ExtensionMigrationError("extension migration target versions_root must be an absolute pathlib.Path")
        expected_schema = extension_migration_schema(self.target_id)
        if self.version_table_schema != expected_schema:
            raise ExtensionMigrationError(
                f"extension migration target schema must be the canonical derived value {expected_schema!r}"
            )

    @property
    def is_core(self) -> bool:
        return self.target_id == _CORE_TARGET_ID


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    """Core-first migration targets for one AgentFlow runtime composition."""

    targets: tuple[MigrationTarget, ...]


def extension_migration_schema(extension_id: str) -> str:
    """Derive a deterministic PostgreSQL schema identifier within 63 bytes."""
    if not isinstance(extension_id, str) or not _KEBAB_NAME_RE.fullmatch(extension_id):
        raise ValueError("extension_id must be lowercase kebab-case")
    # Use the complete extension id as the digest input. The 196-bit suffix
    # consumes PostgreSQL's identifier budget without prefix truncation risk.
    digest = hashlib.sha256(extension_id.encode("utf-8")).hexdigest()[:_SCHEMA_DIGEST_LENGTH]
    return f"{_SCHEMA_PREFIX}{digest}"


def _revision_prefix(extension_id: str) -> str:
    return f"{extension_id.replace('-', '_')}_"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _extension_environment_root() -> Path:
    return Path(__file__).resolve().parent / "alembic"


def _core_config() -> Config:
    # Resolve migrations beside the installed modules, independently of the
    # caller's working directory. A wheel has no repository-level alembic.ini.
    config = Config()
    config.set_main_option("script_location", str(_repo_root() / "migrations"))
    config.set_main_option("path_separator", "os")
    return config


def _extension_config(target: MigrationTarget) -> Config:
    # MigrationTarget.__post_init__ requires both lineage fields on every extension target.
    assert target.versions_root is not None and target.version_table_schema is not None
    config = Config()
    config.set_main_option("script_location", str(_extension_environment_root()))
    config.set_main_option("version_locations", str(target.versions_root))
    config.set_main_option("path_separator", "os")
    config.set_main_option("prepend_sys_path", str(_repo_root()))
    config.attributes["extension_id"] = target.target_id
    config.attributes["version_table_schema"] = target.version_table_schema
    return config


def _extension_script_directory(versions_root: Path) -> ScriptDirectory:
    return ScriptDirectory(
        dir=str(_extension_environment_root()),
        version_locations=[str(versions_root)],
    )


def _extension_target(extension_id: str, versions_root: Path) -> MigrationTarget:
    resolved_root = versions_root.resolve()
    try:
        script = _extension_script_directory(resolved_root)
        heads = tuple(script.get_heads())
        revisions = tuple(script.walk_revisions())
    except (ResolutionError, KeyError, ValueError) as exc:
        raise ExtensionMigrationError(f"Extension {extension_id!r} has an invalid Alembic lineage: {exc}") from exc
    if len(heads) != 1:
        raise ExtensionMigrationError(
            f"Extension {extension_id!r} must have exactly one Alembic head; found {list(heads)}"
        )
    if not revisions:
        raise ExtensionMigrationError(f"Extension {extension_id!r} migration set contains no revisions")

    prefix = _revision_prefix(extension_id)
    invalid_revisions = sorted(
        revision.revision
        for revision in revisions
        if not _REVISION_ID_RE.fullmatch(revision.revision) or not revision.revision.startswith(prefix)
    )
    if invalid_revisions:
        raise ExtensionMigrationError(
            f"Extension {extension_id!r} revision ids must start with {prefix!r}: {invalid_revisions}"
        )
    return MigrationTarget(
        target_id=extension_id,
        head=heads[0],
        versions_root=resolved_root,
        version_table_schema=extension_migration_schema(extension_id),
        known_revisions=frozenset(revision.revision for revision in revisions),
    )


@lru_cache(maxsize=16)
def _build_migration_plan(module_names: tuple[str, ...]) -> MigrationPlan:
    core_script = ScriptDirectory.from_config(_core_config())
    core_heads = tuple(core_script.get_heads())
    if len(core_heads) != 1:
        raise ExtensionMigrationError(f"AgentFlow core must have exactly one Alembic head; found {list(core_heads)}")
    core_revisions = frozenset(revision.revision for revision in core_script.walk_revisions())

    try:
        discovered = discover_extensions(module_names)
    except ExtensionLoadError as exc:
        raise ExtensionMigrationError(f"Configured extension descriptors are invalid: {exc}") from exc
    extension_targets: list[MigrationTarget] = []
    roots: dict[Path, str] = {}
    for loaded in sorted(discovered.loaded_extensions, key=lambda item: item.descriptor.id):
        migration_set = loaded.descriptor.migrations
        if migration_set is None:
            continue
        resolved_root = migration_set.versions_root.resolve()
        existing_owner = roots.get(resolved_root)
        if existing_owner is not None:
            raise ExtensionMigrationError(
                f"Extensions {existing_owner!r} and {loaded.descriptor.id!r} share migration root {resolved_root}"
            )
        roots[resolved_root] = loaded.descriptor.id
        extension_targets.append(_extension_target(loaded.descriptor.id, resolved_root))

    return MigrationPlan(
        targets=(
            MigrationTarget(target_id=_CORE_TARGET_ID, head=core_heads[0], known_revisions=core_revisions),
            *extension_targets,
        )
    )


def build_migration_plan(module_names: tuple[str, ...] | list[str] | None = None) -> MigrationPlan:
    """Build the cached core-first migration plan without running extension callbacks."""
    if module_names is None:
        module_names = config_settings.AGENTFLOW_EXTENSION_MODULES
    return _build_migration_plan(tuple(module_names))


@dataclass(frozen=True, slots=True)
class PendingRevision:
    """One revision an upgrade to the target head would apply, with its compatibility (always False for extensions)."""

    revision: str
    backward_compatible: bool


def revision_backward_compatible(script: Script) -> bool:
    """Return the revision's module-level ``backward_compatible`` declaration.

    True means the previous release's code keeps working against the upgraded schema, so the
    migration may run while that code still serves traffic.
    """
    declared = getattr(script.module, "backward_compatible", None)
    if declared is None:
        # Bundled `migrations` content must stay unloaded for extension-only workers.
        from migrations.reconciled_history import (  # noqa: PLC0415  # LAYER-1[bundled-content]: bundled migrations content loads only for legacy revisions
            legacy_backward_compatible,
        )

        legacy_declared = legacy_backward_compatible(script)
        if legacy_declared is not None:
            return legacy_declared
    if not isinstance(declared, bool):
        raise ExtensionMigrationError(
            f"Migration {script.revision!r} must declare module-level backward_compatible = True or False; "
            f"found {declared!r}"
        )
    return declared


def revision_compatible_after(script: Script) -> str | None:
    """Return the revision's module-level ``compatible_after``: the revision a database must already have applied.

    A contract revision (one that drops what earlier code mapped) names a revision merged after the code stopped
    mapping the objects. A database that had applied it before this upgrade was last served by code that no longer
    names them, so the drop may run while that code serves; a database still behind it may not.
    """
    declared = getattr(script.module, "compatible_after", None)
    if declared is None:
        return None
    if not isinstance(declared, str) or not declared.strip():
        raise ExtensionMigrationError(
            f"Migration {script.revision!r} must declare compatible_after as a revision id string; found {declared!r}"
        )
    return declared


def _backward_compatible_from(script_directory: ScriptDirectory, step: Script, pending: frozenset[str]) -> bool:
    if not revision_backward_compatible(step):
        return False
    after = revision_compatible_after(step)
    if after is None:
        return True
    try:
        script_directory.get_revision(after)
    except CommandError as exc:
        raise ExtensionMigrationError(
            f"Migration {step.revision!r} declares compatible_after = {after!r}, which is not a known revision"
        ) from exc
    return after not in pending


@lru_cache(maxsize=16)
def _target_script_directory(target: MigrationTarget) -> ScriptDirectory:
    if target.is_core:
        return ScriptDirectory.from_config(_core_config())
    # MigrationTarget.__post_init__ requires versions_root on every extension target.
    assert target.versions_root is not None
    return _extension_script_directory(target.versions_root)


def pending_revisions(target: MigrationTarget, recorded_revisions: Sequence[str]) -> tuple[PendingRevision, ...]:
    """List the revisions ``alembic upgrade head`` applies from the recorded version rows, in upgrade order.

    Core revisions report their required ``backward_compatible`` declaration, narrowed by ``compatible_after``: a
    revision that names one this upgrade still has to apply reports ``False``. Extension revisions always report
    ``False``: an extension lineage is never assumed rolling-compatible, so it always runs in strict maintenance.

    An empty ``recorded_revisions`` means the lineage has never been applied. A recorded revision this
    image does not know raises, because the upgrade itself would fail.
    """
    script = _target_script_directory(target)
    try:
        # Alembic passes a tuple of current heads to this planner in command.upgrade, despite its str annotation.
        steps = script._upgrade_revs(target.head, tuple(recorded_revisions))  # pyright: ignore[reportArgumentType]
    except CommandError as exc:
        raise ExtensionMigrationError(
            f"Migration target {target.target_id!r} cannot plan an upgrade from {list(recorded_revisions)}: {exc}"
        ) from exc
    pending = frozenset(step.revision.revision for step in steps)
    return tuple(
        PendingRevision(
            revision=step.revision.revision,
            # Extension lineages always need strict maintenance (docs/extending.md): their revisions declare nothing
            # and are never treated as safe to run under the previous release's traffic.
            backward_compatible=target.is_core and _backward_compatible_from(script, step.revision, pending),
        )
        for step in steps
    )


def alembic_config_for_target(target: MigrationTarget, *, database_url: str) -> Config:
    """Create the core-owned Alembic config for one migration target."""
    config = _core_config() if target.is_core else _extension_config(target)
    config.attributes["database_url"] = database_url
    return config


def run_migration_plan(
    *,
    database_url: str,
    module_names: tuple[str, ...] | list[str] | None = None,
) -> MigrationPlan:
    """Upgrade core, then each configured extension in deterministic id order."""
    if not isinstance(database_url, str) or not database_url.strip():
        raise ValueError("database_url must be a non-empty string")
    plan = build_migration_plan(module_names)
    for target in plan.targets:
        command.upgrade(alembic_config_for_target(target, database_url=database_url), "head")
    return plan


__all__ = [
    "ExtensionMigrationError",
    "MigrationPlan",
    "MigrationTarget",
    "PendingRevision",
    "alembic_config_for_target",
    "build_migration_plan",
    "extension_migration_schema",
    "pending_revisions",
    "revision_backward_compatible",
    "revision_compatible_after",
    "run_migration_plan",
]
