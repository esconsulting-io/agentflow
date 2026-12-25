"""
Prompt content discovery.

Each prompt block lives in its own folder under ``prompts/static/`` or
``prompts/dynamic/``:

    prompts/static/<name>/PROMPT.md   — static content (YAML frontmatter + markdown body)
    prompts/dynamic/<name>/PROMPT.py  — dynamic content (@prompt_block-decorated async function)

The subtree (``static`` vs ``dynamic``) matches ``PromptBlockType`` and tells
authors at a glance which kind of block they are looking at. The folder name
is the canonical block name. A numeric prefix on the folder (``10-soul``,
``20-role``) is stripped from the name and used as the explicit ``order``
value, which makes the render sequence visible in ``ls`` for static blocks.

A folder under ``static/`` must contain ``PROMPT.md``; a folder under
``dynamic/`` must contain ``PROMPT.py``. Mixing types is rejected.

Underscore-prefixed folders (``_template``, ``_drafts``) are skipped; they
exist for copy-from-template workflows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import sys
from typing import Any, cast

from agentflow_core.content_frontmatter import parse_frontmatter
from agentflow_core.content_layout import split_order_prefix
from agentflow_core.content_sources import ContentLayer, ContentSource, validate_extension_collision
from agentflow_core.content_sources.registry import content_report
from agentflow_core.core_paths import BUNDLED_ROOT, IMPORT_ROOT, PACKAGE_ROOT
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import (
    Category,
    PromptBlockRegistration,
    prompt_block_name_context,
    prompt_block_registry,
    static_block,
)
from agentflow_core.security.redaction import exception_log_data

logger = get_logger()

_PROMPT_MD = "PROMPT.md"
_PROMPT_PY = "PROMPT.py"
_ALLOWED_FRONTMATTER = frozenset(
    ("agents", "roles", "order", "category", "description", "default_enabled", "direct_only")
)
_STATIC_SUBDIR = "static"
_DYNAMIC_SUBDIR = "dynamic"


@dataclass(slots=True)
class PromptDiscoveryResult:
    static: list[str] = field(default_factory=list)
    dynamic: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def discover_prompts(
    root: Path,
    *,
    skip_existing: bool = False,
    raise_on_failure: bool = False,
    source_layer: ContentLayer = "framework",
) -> PromptDiscoveryResult:
    """Scan ``<root>/static/`` and ``<root>/dynamic/`` for prompt block folders."""
    result = PromptDiscoveryResult()
    if not root.exists():
        logger.debug(f"Prompt directory does not exist: {root}")
        return result
    if not root.is_dir():
        logger.warning(f"Prompt path is not a directory: {root}", event="prompt.discovery.not_a_directory")
        return result

    existing_names: frozenset[str] = frozenset()
    if skip_existing:
        existing_names = frozenset(prompt_block_registry._blocks)

    for subdir, expected_file in ((_STATIC_SUBDIR, _PROMPT_MD), (_DYNAMIC_SUBDIR, _PROMPT_PY)):
        subtree = root / subdir
        if not subtree.is_dir():
            continue
        seen_prefix_orders: dict[int, Path] = {}
        for folder in sorted(subtree.iterdir(), key=lambda p: p.name):
            if not folder.is_dir() or folder.name.startswith("_") or folder.name.startswith("."):
                continue
            try:
                folder_name, prefix_order = split_order_prefix(folder.name)
                if prefix_order is not None:
                    existing_folder = seen_prefix_orders.get(prefix_order)
                    if existing_folder is not None:
                        raise ValueError(
                            f"Duplicate prompt folder order prefix {prefix_order}: {existing_folder} and {folder}"
                        )
                    seen_prefix_orders[prefix_order] = folder
                kind = _register_folder(
                    folder,
                    name=folder_name,
                    order=prefix_order,
                    expected_file=expected_file,
                    existing_names=existing_names,
                    source=ContentSource(source_layer, folder),
                )
            except Exception as exc:  # noqa: BLE001 — want every folder's failure captured
                result.errors[str(folder)] = str(exc)
                logger.warning(
                    "Failed to load prompt",
                    event="prompt.discovery.load_failed",
                    data={"folder": str(folder), **exception_log_data(exc)},
                )
                if raise_on_failure:
                    raise
                continue
            if kind == "skipped":
                continue
            if source_layer == "extension" and (report := content_report(root)) is not None:
                report.add("prompt", folder_name)
            if kind == "static":
                result.static.append(folder_name)
            else:
                result.dynamic.append(folder_name)
    return result


def _register_folder(
    folder: Path,
    *,
    name: str,
    order: int | None,
    expected_file: str,
    existing_names: frozenset[str],
    source: ContentSource,
) -> str:
    md = folder / _PROMPT_MD
    py = folder / _PROMPT_PY
    if name in existing_names:
        existing = prompt_block_registry.get_block(name)
        if existing is not None:
            validate_extension_collision("prompt", name, existing._content_source, source)
        if source.layer == "extension" and (report := content_report(folder)) is not None:
            if existing is None or existing._content_source != source:
                report.duplicate("prompt", name)
            return "skipped"
        logger.warning(
            f"Skipping prompt block {name!r} from {folder}; first registration wins",
            event="prompt.discovery.duplicate_skipped",
        )
        return "skipped"

    if expected_file == _PROMPT_MD:
        if py.exists():
            raise ValueError(
                f"Folder {folder} is under static/ but contains {_PROMPT_PY}. "
                f"Move dynamic blocks under prompts/{_DYNAMIC_SUBDIR}/."
            )
        if not md.exists():
            raise ValueError(
                f"Folder {folder} is under static/ but has no {_PROMPT_MD}. "
                f"Static content uses .md; dynamic content goes under prompts/{_DYNAMIC_SUBDIR}/."
            )
        _register_static_from_md(md, name=name, order=order)
        registration = prompt_block_registry.get_block(name)
        assert registration is not None
        registration._content_source = source
        return "static"

    if md.exists():
        raise ValueError(
            f"Folder {folder} is under dynamic/ but contains {_PROMPT_MD}. "
            f"Move static blocks under prompts/{_STATIC_SUBDIR}/."
        )
    if not py.exists():
        raise ValueError(
            f"Folder {folder} is under dynamic/ but has no {_PROMPT_PY}. "
            f"Dynamic content uses .py; static content goes under prompts/{_STATIC_SUBDIR}/."
        )
    _import_prompt_module(py, name=name)
    registration = prompt_block_registry.get_block(name)
    assert registration is not None
    registration._content_source = source
    return "dynamic"


def _register_static_from_md(path: Path, *, name: str, order: int | None) -> None:
    frontmatter, raw_body = parse_frontmatter(path)
    body = raw_body.lstrip("\n").rstrip()
    if not body:
        raise ValueError(f"{path} has empty body — a PROMPT.md without content is not useful")
    _validate_frontmatter_keys(frontmatter, path)

    category = _frontmatter_string(frontmatter, "category", path, default="context")
    description = _frontmatter_string(frontmatter, "description", path, default="")
    final_order = _frontmatter_order(frontmatter, path, default=order)
    default_enabled = _frontmatter_bool(frontmatter, "default_enabled", path, default=True)
    direct_only = _frontmatter_bool(frontmatter, "direct_only", path, default=False)

    try:
        static_block(
            name,
            body,
            agents=frontmatter.get("agents"),
            roles=frontmatter.get("roles"),
            category=cast(Category, category),
            order=final_order,
            description=description,
            default_enabled=default_enabled,
            direct_only=direct_only,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _import_prompt_module(path: Path, *, name: str) -> None:
    """Import a PROMPT.py file by filesystem path (no package required)."""
    module_name = f"_prompts.{name}"
    if path.is_relative_to(PACKAGE_ROOT):
        module_name = ".".join(path.relative_to(IMPORT_ROOT).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load prompt module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    sys.modules[f"_prompts.{name}"] = module
    before = dict(prompt_block_registry._blocks)

    try:
        with prompt_block_name_context(name):
            spec.loader.exec_module(module)
        _validate_dynamic_prompt_registration(path, name=name, before=before)
    except BaseException:
        # Don't leave a broken module in sys.modules — the next discovery scan
        # or a direct import would see a half-initialized module.
        sys.modules.pop(module_name, None)
        sys.modules.pop(f"_prompts.{name}", None)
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


def _frontmatter_string(metadata: dict[str, Any], field_name: str, path: Path, *, default: str) -> str:
    if field_name not in metadata:
        return default
    value = metadata[field_name]
    if not isinstance(value, str):
        raise ValueError(f"{path}: ``{field_name}`` frontmatter field must be a string")
    if value != value.strip():
        raise ValueError(f"{path}: ``{field_name}`` frontmatter field cannot contain leading or trailing whitespace")
    if not value:
        raise ValueError(f"{path}: ``{field_name}`` frontmatter field cannot be blank")
    return value


def _frontmatter_bool(metadata: dict[str, Any], field_name: str, path: Path, *, default: bool) -> bool:
    if field_name not in metadata:
        return default
    value = metadata[field_name]
    if not isinstance(value, bool):
        raise ValueError(f"{path}: ``{field_name}`` frontmatter field must be a boolean")
    return value


def _frontmatter_order(metadata: dict[str, Any], path: Path, *, default: int | None) -> int | None:
    if "order" not in metadata:
        return default
    value = metadata["order"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path}: ``order`` frontmatter field must be an integer")
    return value


def default_prompt_root() -> Path:
    """Optional installation prompts shipped at ``<repo_root>/prompts``."""
    return BUNDLED_ROOT / "prompts"


__all__ = [
    "PromptDiscoveryResult",
    "default_prompt_root",
    "discover_prompts",
]
