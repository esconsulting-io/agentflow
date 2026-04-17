"""
Artifact discovery.

Each artifact type lives in its own folder under ``artifacts/``:

    artifacts/<type>/ARTIFACT.py

The folder name must match the ``type=`` kwarg on the ``@artifact``
decorator inside ARTIFACT.py (discovery validates this at startup).
Underscore-prefixed folders (``_template``, ``_drafts``) are skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import sys

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_ARTIFACT_PY = "ARTIFACT.py"


@dataclass(slots=True)
class ArtifactDiscoveryResult:
    loaded: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.loaded)


def discover_artifacts(root: Path) -> ArtifactDiscoveryResult:
    """Scan ``root`` for ``<type>/ARTIFACT.py`` folders and import each."""
    result = ArtifactDiscoveryResult()
    if not root.exists():
        logger.debug("Artifact directory does not exist: %s", root)
        return result
    if not root.is_dir():
        logger.warning("Artifact path is not a directory: %s", root)
        return result

    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or folder.name.startswith("_") or folder.name.startswith("."):
            continue
        py = folder / _ARTIFACT_PY
        if not py.exists():
            result.errors[str(folder)] = f"missing {_ARTIFACT_PY}"
            logger.warning("Artifact folder %s has no %s", folder, _ARTIFACT_PY)
            continue
        try:
            _import_artifact_module(py, type_name=folder.name)
        except Exception as exc:  # noqa: BLE001
            result.errors[str(folder)] = str(exc)
            logger.warning("Failed to load artifact at %s: %s", folder, exc)
            continue
        result.loaded.append(folder.name)
    return result


def _import_artifact_module(path: Path, *, type_name: str) -> None:
    """Import an ARTIFACT.py file by path (no package required).

    Validates that the ``@artifact(type=...)`` kwarg matches the enclosing
    folder name so a typo can't silently register under a different type —
    that would break the "folder name is canonical" invariant the rest of
    the discovery code relies on (e.g. inspect, manifest, customer extension).
    """
    from framework.artifacts.artifact import ARTIFACTS

    module_name = f"_artifacts.{type_name}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load artifact module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    before = set(ARTIFACTS)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise

    added = set(ARTIFACTS) - before
    if not added:
        # An ARTIFACT.py that imports cleanly but never calls @artifact. Not
        # fatal (e.g. the template relies on user editing) but worth surfacing.
        logger.warning("Artifact folder %s: ARTIFACT.py ran but registered no artifact", path)
        return
    if type_name not in added:
        # Roll back the mistaken registrations so a typo doesn't leave the
        # system in a state where the wrong-typed artifact is still callable.
        from framework.prompts.block_registry import global_prompt_block_registry

        others = sorted(added)
        for wrong_type in added:
            ARTIFACTS.pop(wrong_type, None)
            # No public unregister API — this rollback path is private to
            # discovery and only runs when we're about to raise anyway.
            global_prompt_block_registry._blocks.pop(f"artifact_{wrong_type}", None)  # noqa: SLF001
        raise ValueError(
            f"{path}: @artifact(type={others[0]!r}) does not match folder name "
            f"{type_name!r}. The folder name must equal the decorator's type= kwarg."
        )


def default_artifact_root() -> Path:
    """Framework-shipped artifacts live at ``<repo_root>/artifacts``."""
    return Path(__file__).resolve().parents[2] / "artifacts"


__all__ = [
    "ArtifactDiscoveryResult",
    "default_artifact_root",
    "discover_artifacts",
]
