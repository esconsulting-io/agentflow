"""Core-owned planning and execution for independent extension migrations."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError

from framework.extensions.loader import ExtensionLoadError, discover_extensions

_CORE_TARGET_ID = "core"
_SCHEMA_PREFIX = "agentflow_ext_"
_SCHEMA_DIGEST_LENGTH = 49
_EXTENSION_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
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
        if not isinstance(self.target_id, str) or not _EXTENSION_ID_RE.fullmatch(self.target_id):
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
    if not isinstance(extension_id, str) or not _EXTENSION_ID_RE.fullmatch(extension_id):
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
    if target.versions_root is None or target.version_table_schema is None:
        raise ExtensionMigrationError(f"Extension migration target {target.target_id!r} is incomplete")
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
        discovered = discover_extensions(module_names, raise_on_failure=True)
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
        from config import settings as config_settings

        module_names = config_settings.AGENTFLOW_EXTENSION_MODULES
    return _build_migration_plan(tuple(module_names))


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
    "alembic_config_for_target",
    "build_migration_plan",
    "extension_migration_schema",
    "run_migration_plan",
]
