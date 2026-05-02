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

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import sys
from typing import Any

from framework.content_frontmatter import parse_frontmatter
from framework.content_layout import split_order_prefix
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import (
    Category,
    PromptBlockRegistration,
    prompt_block_name_context,
    prompt_block_registry,
)

logger = get_logger()

_PROMPT_MD = "PROMPT.md"
_PROMPT_PY = "PROMPT.py"
_ALLOWED_FRONTMATTER = frozenset(("agents", "order", "category", "description"))


@dataclass(slots=True)
class PromptDiscoveryResult:
    static: list[str] = field(default_factory=list)
    dynamic: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.static) + len(self.dynamic)


def discover_prompts(root: Path, *, skip_existing: bool = False) -> PromptDiscoveryResult:
    """Scan ``root`` for ``<name>/PROMPT.md`` and ``<name>/PROMPT.py`` folders."""
    result = PromptDiscoveryResult()
    if not root.exists():
        logger.debug(f"Prompt directory does not exist: {root}")
        return result
    if not root.is_dir():
        logger.warning(f"Prompt path is not a directory: {root}")
        return result

    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or folder.name.startswith("_") or folder.name.startswith("."):
            continue
        try:
            kind, name = _register_folder(folder, skip_existing=skip_existing)
        except Exception as exc:  # noqa: BLE001 — want every folder's failure captured
            result.errors[str(folder)] = str(exc)
            logger.warning(f"Failed to load prompt at {folder}: {exc}")
            continue
        if kind == "skipped":
            continue
        if kind == "static":
            result.static.append(name)
        else:
            result.dynamic.append(name)
    return result


def _register_folder(folder: Path, *, skip_existing: bool = False) -> tuple[str, str]:
    md = folder / _PROMPT_MD
    py = folder / _PROMPT_PY
    if md.exists() and py.exists():
        raise ValueError(
            f"Folder {folder.name!r} contains both {_PROMPT_MD} and {_PROMPT_PY}. "
            "Exactly one is expected — static content uses .md, dynamic content uses .py."
        )

    name, order = split_order_prefix(folder.name)
    if skip_existing:
        from framework.prompts.block_registry import prompt_block_registry

        if prompt_block_registry.get_block(name) is not None:
            logger.warning(f"Skipping prompt block {name!r} from {folder}; first registration wins")
            return "skipped", name

    if md.exists():
        _register_static_from_md(md, name=name, order=order)
        return "static", name
    if py.exists():
        _import_prompt_module(py, name=name)
        return "dynamic", name
    raise ValueError(f"Folder {folder.name!r} has no {_PROMPT_MD} or {_PROMPT_PY}")


def _register_static_from_md(path: Path, *, name: str, order: int | None) -> None:
    frontmatter, raw_body = parse_frontmatter(path)
    body = raw_body.lstrip("\n").rstrip()
    if not body:
        raise ValueError(f"{path} has empty body — a PROMPT.md without content is not useful")
    _validate_frontmatter_keys(frontmatter, path)

    raw_agents = frontmatter.get("agents")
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
    before = dict(prompt_block_registry._blocks)

    try:
        with prompt_block_name_context(name):
            spec.loader.exec_module(module)
        _validate_dynamic_prompt_registration(path, name=name, before=before)
    except BaseException:
        # Don't leave a broken module in sys.modules — the next discovery scan
        # or a direct import would see a half-initialized module.
        sys.modules.pop(module_name, None)
        prompt_block_registry._blocks = before
        raise


def _validate_dynamic_prompt_registration(
    path: Path,
    *,
    name: str,
    before: dict[str, PromptBlockRegistration],
) -> None:
    after = prompt_block_registry._blocks
    changed_names = {block_name for block_name, registration in after.items() if before.get(block_name) != registration}
    removed_names = set(before) - set(after)

    if removed_names:
        raise ValueError(f"{path} removed existing prompt block registrations: {sorted(removed_names)}")

    unexpected_names = changed_names - {name}
    if unexpected_names:
        raise ValueError(
            f"{path} registered unexpected prompt block(s) {sorted(unexpected_names)}. "
            f"PROMPT.py must register exactly the folder's canonical name: {name!r}."
        )

    if name not in after:
        raise ValueError(
            f"{path} did not register prompt block {name!r}. Use @prompt_block(name={name!r}, ...) inside PROMPT.py."
        )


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
