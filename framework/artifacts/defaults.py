"""
Framework-shipped artifact defaults — read at bootstrap time and upserted
into each tenant's ``artifacts`` table.

``_DEFAULTS`` is populated from two registration paths:

1. **``artifacts/<type>/ARTIFACT.py`` files** at the repo root, discovered by
   ``load_artifact_defaults()``. The ``@artifact`` decorator in
   ``framework.artifacts.specs`` populates ``_DEFAULTS`` (via
   ``register_default``) and ``_SUMMARIZERS`` atomically for each file.
2. **Cache-ref tools** via ``@tool(cache_ref=True, summarizer=fn)`` — see
   ``_register_cache_ref_artifact`` in ``framework.decorators.tool``.

Each entry carries metadata + the ``summarizer_name`` key into the
``framework.artifacts.summarizers`` registry. Bootstrap also reads
``default_agents`` to populate the ``agent_artifacts`` junction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import sys
import uuid

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Stable namespace so the same artifact name always maps to the same UUID
# across processes and tenants.
_ARTIFACT_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000002")


def artifact_id_for(name: str) -> str:
    """Deterministic UUID for a framework-shipped artifact, keyed on name."""
    return str(uuid.uuid5(_ARTIFACT_ID_NAMESPACE, name))


@dataclass(slots=True)
class ArtifactDefault:
    name: str
    description: str
    body: str  # the teaching prompt
    label: str
    icon: str
    default_status: str = "Draft"
    streaming_status: str = ""
    # Ordered dict of state-flag → timestamp-field-name (or None). Resolution
    # semantics (see ``framework.artifacts.catalog.derive_status``): when the
    # runtime state dict has multiple flags truthy, the LATER-declared action
    # wins. Declare entries in order of increasing priority — e.g. a draft
    # that can be either ``sent`` or ``deleted`` should declare ``deleted``
    # last so deletion masks a prior send.
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"
    summarizer_name: str | None = None
    default_agents: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return artifact_id_for(self.name)


# Populated by:
#   - ``load_artifact_defaults()`` importing ``artifacts/<type>/ARTIFACT.py`` files
#     (each triggers the ``@artifact`` decorator in ``framework.artifacts.specs``)
#   - ``_register_cache_ref_artifact`` in ``framework.decorators.tool`` via
#     ``@tool(cache_ref=True)``
# Keyed by name for O(1) dedup and lookup.
_DEFAULTS: dict[str, ArtifactDefault] = {}


def _default_artifacts_root() -> Path:
    """Repo-root ``artifacts/`` directory scanned for ``<type>/ARTIFACT.py`` files.

    Mirrors ``framework.skills.defaults._default_skills_root``.
    """
    return Path(__file__).resolve().parents[2] / "artifacts"


def _import_artifact_module(type_name: str, path: Path) -> None:
    """Import one ``ARTIFACT.py`` so its ``@artifact`` side-effect fires.

    Uses a stable ``framework.artifacts._discovered.<type>`` module name so
    sys.modules caches the import; subsequent scans short-circuit and do not
    re-fire the decorator.
    """
    module_name = f"framework.artifacts._discovered.{type_name}"
    if module_name in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not build module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # Roll back the sys.modules entry so a later retry can surface the
        # import error cleanly instead of silently short-circuiting.
        sys.modules.pop(module_name, None)
        raise


def load_artifact_defaults(
    root: Path | None = None,
    *,
    strict: bool = False,
) -> list[ArtifactDefault]:
    """Return all framework-shipped artifact defaults.

    Walks ``<root>/<type>/ARTIFACT.py`` and imports each file (whose
    ``@artifact`` decorator registers into ``_DEFAULTS`` and ``_SUMMARIZERS``),
    then returns ``_DEFAULTS.values()`` — which also includes any cache-ref
    tool registrations that fired at import time. Underscore-prefixed folders
    are treated as templates and skipped.

    Mirrors ``framework.skills.defaults.load_skill_defaults``. ``strict=True``
    raises on invalid entries (for non-prod startup); the default logs and
    skips so a single broken file can't take down the tenant bootstrap.
    """
    base = root or _default_artifacts_root()
    if base.is_dir():
        for type_dir in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
            artifact_py = type_dir / "ARTIFACT.py"
            if not artifact_py.is_file():
                # Empty folder — surface only under strict validation. This is
                # benign for work-in-progress types being scaffolded before
                # their ARTIFACT.py lands.
                if strict:
                    raise ValueError(f"Missing ARTIFACT.py in {type_dir}")
                continue
            try:
                _import_artifact_module(type_dir.name, artifact_py)
            except Exception as exc:
                if strict:
                    raise
                logger.warning(
                    f"Skipping invalid artifact at {type_dir}: {exc}",
                    event="artifact.discovery.import_failed",
                    data={"dir": str(type_dir), "error": str(exc)},
                )
                continue
            # Folder-name ↔ ``@artifact(type=...)`` kwarg must match. Catches
            # the common copy-the-template-and-forget-to-rename-type bug where
            # the decorator registers under the template's placeholder name.
            if type_dir.name not in _DEFAULTS:
                msg = (
                    f"Artifact folder {type_dir.name!r} imported but no entry "
                    f"matching that name appeared in _DEFAULTS. Ensure "
                    f"ARTIFACT.py declares @artifact(type={type_dir.name!r}, ...)."
                )
                if strict:
                    raise ValueError(msg)
                logger.warning(
                    msg,
                    event="artifact.discovery.name_mismatch",
                    data={"dir": str(type_dir)},
                )

    return list(_DEFAULTS.values())


def register_default(default: ArtifactDefault) -> None:
    """Add a default at import time (used by ``@tool(cache_ref=True)`` and
    by the ``@artifact`` decorator via ``framework.artifacts.specs``). Skips
    if a default with the same name is already registered — the first
    registration wins."""
    _DEFAULTS.setdefault(default.name, default)


__all__ = [
    "ArtifactDefault",
    "artifact_id_for",
    "load_artifact_defaults",
    "register_default",
]
