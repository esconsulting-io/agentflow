"""
Prompt content discovery.

Each prompt block lives in its own folder:

    prompts/<name>/PROMPT.md   — static content (YAML frontmatter + markdown body)
    prompts/<name>/PROMPT.py   — dynamic content (@prompt_block-decorated async function)

The folder name is the canonical block name. A numeric prefix on the folder
(``10-soul``, ``20-role``) is stripped from the name and used as the
explicit ``order`` value, which makes the render sequence visible in ``ls``.

A folder with both ``PROMPT.md`` and ``PROMPT.py`` is an error — the block
would otherwise be registered twice with conflicting content.

Underscore-prefixed folders (``_template``, ``_drafts``) are skipped; they
exist for copy-from-template workflows.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any

from framework.content_frontmatter import parse_frontmatter
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import Category

logger = get_logger()

# Set by discovery before importing a folder's PROMPT.py so that
# ``@prompt_block`` (when called without an explicit ``name=`` kwarg) can
# resolve the block name from the enclosing folder. This lets a PROMPT.py
# author declare only ``@prompt_block(agent=[...])`` without repeating the
# folder name in the decorator — one source of truth per block.
_CURRENT_FOLDER_NAME: ContextVar[str | None] = ContextVar("prompt_folder_name", default=None)


def current_discovery_folder_name() -> str | None:
    """Return the folder name of the PROMPT.py currently being imported, if any."""
    return _CURRENT_FOLDER_NAME.get()


_PROMPT_MD = "PROMPT.md"
_PROMPT_PY = "PROMPT.py"
_NUMERIC_PREFIX = re.compile(r"^(\d+)-(.+)$")
_ALLOWED_FRONTMATTER = frozenset(("agents", "agent", "order", "category", "description"))


@dataclass(slots=True)
class PromptDiscoveryResult:
    static: list[str] = field(default_factory=list)
    dynamic: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.static) + len(self.dynamic)


def discover_prompts(root: Path) -> PromptDiscoveryResult:
    """Scan ``root`` for ``<name>/PROMPT.md`` and ``<name>/PROMPT.py`` folders."""
    result = PromptDiscoveryResult()
    if not root.exists():
        logger.debug("Prompt directory does not exist: %s", root)
        return result
    if not root.is_dir():
        logger.warning("Prompt path is not a directory: %s", root)
        return result

    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or folder.name.startswith("_") or folder.name.startswith("."):
            continue
        try:
            kind, name = _register_folder(folder)
        except Exception as exc:  # noqa: BLE001 — want every folder's failure captured
            result.errors[str(folder)] = str(exc)
            logger.warning("Failed to load prompt at %s: %s", folder, exc)
            continue
        if kind == "static":
            result.static.append(name)
        else:
            result.dynamic.append(name)
    return result


def _register_folder(folder: Path) -> tuple[str, str]:
    md = folder / _PROMPT_MD
    py = folder / _PROMPT_PY
    if md.exists() and py.exists():
        raise ValueError(
            f"Folder {folder.name!r} contains both {_PROMPT_MD} and {_PROMPT_PY}. "
            "Exactly one is expected — static content uses .md, dynamic content uses .py."
        )

    name, order = _split_prefix(folder.name)
    if md.exists():
        _register_static_from_md(md, name=name, order=order)
        return "static", name
    if py.exists():
        _import_prompt_module(py, name=name)
        return "dynamic", name
    raise ValueError(f"Folder {folder.name!r} has no {_PROMPT_MD} or {_PROMPT_PY}")


def _split_prefix(folder_name: str) -> tuple[str, int | None]:
    """Strip a leading ``N-`` prefix; return (canonical_name, order or None)."""
    match = _NUMERIC_PREFIX.match(folder_name)
    if not match:
        return folder_name, None
    return match.group(2), int(match.group(1))


def _register_static_from_md(path: Path, *, name: str, order: int | None) -> None:
    frontmatter, raw_body = parse_frontmatter(path)
    body = raw_body.lstrip("\n").rstrip()
    if not body:
        raise ValueError(f"{path} has empty body — a PROMPT.md without content is not useful")
    _validate_frontmatter_keys(frontmatter, path)

    raw_agents = frontmatter.get("agents") or frontmatter.get("agent")
    category: Category = frontmatter.get("category", "context")
    description = frontmatter.get("description", "") or ""
    explicit_order = frontmatter.get("order")
    final_order = explicit_order if explicit_order is not None else order

    from framework.prompts.block_registry import static_block

    try:
        static_block(
            name,
            body,
            agent=raw_agents,
            category=category,
            order=final_order,
            description=description,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _import_prompt_module(path: Path, *, name: str) -> None:
    """Import a PROMPT.py file by filesystem path (no package required)."""
    module_name = f"_prompts.{name}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load prompt module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    # Make the folder name available to any ``@prompt_block`` inside the file
    # so it doesn't have to repeat ``name="<folder_name>"`` — folder is the
    # single source of truth.
    token = _CURRENT_FOLDER_NAME.set(name)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # Don't leave a broken module in sys.modules — the next discovery scan
        # or a direct import would see a half-initialized module.
        sys.modules.pop(module_name, None)
        raise
    finally:
        _CURRENT_FOLDER_NAME.reset(token)


def _validate_frontmatter_keys(metadata: dict[str, Any], path: Path) -> None:
    extras = set(metadata.keys()) - _ALLOWED_FRONTMATTER
    if extras:
        raise ValueError(
            f"Unexpected frontmatter fields in {path}: {sorted(extras)}. Allowed: {sorted(_ALLOWED_FRONTMATTER)}"
        )


# Exposed for tests and the inspect CLI — fast access without re-scanning.
def default_prompt_root() -> Path:
    """Framework-shipped prompts live at ``<repo_root>/prompts``."""
    return Path(__file__).resolve().parents[2] / "prompts"


__all__ = [
    "PromptDiscoveryResult",
    "default_prompt_root",
    "discover_prompts",
]
