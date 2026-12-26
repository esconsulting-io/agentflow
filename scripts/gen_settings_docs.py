"""Generate docs/configuration-reference.md from the code that reads configuration (rulebook CFG-1, CFG-4; C28).

Three sources, all in ``config/``:

- ``Settings`` fields (``agentflow_core/config/settings.py``): name, type, default and the field description.
- Module-level environment reads in ``agentflow_core/config/*.py`` (``_env_bool``,
``_positive_int_env``, ``os.getenv``, ...): the
  variable, how it is parsed, its default and the comment above it.
- ``EnvVar`` declarations in ``agentflow_core/config/environment.py``: variables read directly at call time.

Boolean flags also show their kind and remove-by release from ``agentflow_core/config/flag_registry.py``.

    python scripts/gen_settings_docs.py          # rewrite the reference
    python scripts/gen_settings_docs.py --check  # fail when it is out of date (also rule CFG-1/config-reference)
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
import functools
import operator
from pathlib import Path
import types
import typing
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

OUTPUT = ROOT / "docs" / "configuration-reference.md"
SCANNED = ("agentflow_core/config/settings.py", "agentflow_core/config/tenant_database.py")
# Helpers whose first argument is an environment variable name, and the type they parse to.
_PARSERS = {
    "_env_bool": "bool",
    "_positive_int_env": "positive int",
    "_bounded_positive_int_env": "positive int (capped)",
    "_positive_finite_float_env": "positive float",
    "_optional_deadline_seconds_env": "seconds, 0 = none",
    "_float_env": "float",
    "_optional_positive_int_env": "positive int, 0 = off",
    "_int_env": "int",
    "getenv": "string",
    "_content_packages": "string",
    "get": "string",
}


@dataclass
class Entry:
    name: str
    source: str
    parsed_as: str
    default: str
    description: str
    extra: dict[str, Any] = field(default_factory=dict)


def _comment_above(lines: list[str], lineno: int) -> str:
    comment: list[str] = []
    index = lineno - 2
    while index >= 0 and lines[index].strip().startswith("#"):
        text = lines[index].strip().lstrip("#").strip()
        if not set(text) <= set("=- ") and not text.startswith("="):
            comment.insert(0, text)
        index -= 1
    return " ".join(comment)


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        owner = func.value
        if func.attr == "getenv" and isinstance(owner, ast.Name) and owner.id == "os":
            return "getenv"
        if func.attr == "get" and isinstance(owner, ast.Attribute) and owner.attr == "environ":
            return "get"
    return None


def _default(node: ast.Call, source: str) -> str:
    for keyword in node.keywords:
        if keyword.arg == "default":
            return ast.get_source_segment(source, keyword.value) or ""
    if len(node.args) > 1:
        return ast.get_source_segment(source, node.args[1]) or ""
    return "unset"


_BOUND_SYMBOLS = {"gt": ">", "ge": ">=", "lt": "<", "le": "<=", "maximum": "<="}


def _bounds(node: ast.Call, source: str) -> str:
    """`` (>= 1, <= 100)`` from a parser's bound keywords, or nothing."""
    parts = [
        f"{_BOUND_SYMBOLS[keyword.arg]} {ast.get_source_segment(source, keyword.value)}"
        for keyword in node.keywords
        if keyword.arg in _BOUND_SYMBOLS
    ]
    return f" ({', '.join(parts)})" if parts else ""


def module_env_reads(root: Path = ROOT) -> list[Entry]:
    entries: dict[str, Entry] = {}
    for rel in SCANNED:
        source = (root / rel).read_text(encoding="utf-8")
        lines = source.splitlines()
        tree = ast.parse(source)
        # The statement that contains a read carries the comment (multi-line calls put it above the assignment).
        statement_line = {}
        for statement in ast.walk(tree):
            if isinstance(statement, ast.stmt):
                for child in ast.walk(statement):
                    statement_line.setdefault(id(child), statement.lineno)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name not in _PARSERS or not node.args:
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.isupper()):
                continue
            variable = first.value
            if variable in entries:
                continue
            line = statement_line.get(id(node), node.lineno)
            entries[variable] = Entry(
                name=variable,
                source=f"{rel}:{node.lineno}",
                parsed_as=_PARSERS[name] + _bounds(node, source),
                default=_default(node, source),
                description=_comment_above(lines, line) or _comment_above(lines, node.lineno),
            )
    return list(entries.values())


def _strip_annotated(annotation: Any) -> Any:
    """The annotation without ``Annotated`` metadata (validators render as object addresses)."""
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _strip_annotated(typing.get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType):
        return functools.reduce(operator.or_, (_strip_annotated(arg) for arg in typing.get_args(annotation)))
    return annotation


def settings_fields() -> list[Entry]:
    from agentflow_core.config.settings import Settings

    entries = []
    for name, info in Settings.model_fields.items():
        annotation = _strip_annotated(info.annotation)
        parsed = annotation.__name__ if isinstance(annotation, type) else str(annotation).replace("typing.", "")
        parsed = parsed.replace("pydantic.types.", "")
        default = "required" if info.is_required() else repr(info.get_default(call_default_factory=False))
        if "SecretStr" in str(annotation) and default not in ("None", "required"):
            default = "(secret)"
        entries.append(
            Entry(name, "agentflow_core/config/settings.py: Settings", parsed, default, info.description or "")
        )
    return entries


def environment_vars() -> list[Entry]:
    from agentflow_core.config import environment

    return [
        Entry(
            value.name, "agentflow_core/config/environment.py", "string, read at call time", "unset", value.description
        )
        for value in vars(environment).values()
        if isinstance(value, environment.EnvVar)
    ]


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def render() -> str:
    from agentflow_core.config.flag_registry import FLAGS

    groups = [
        (
            "Settings fields",
            "Typed `Settings` fields, read once at startup through `agentflow_core.config.settings.settings`.",
            settings_fields(),
        ),
        (
            "Module-level settings",
            "Read once when `agentflow_core.config.settings` (or `agentflow_core.config.tenant_database`) is "
            "imported, and validated then.",
            module_env_reads(),
        ),
        (
            "Variables read at call time",
            "Declared in `agentflow_core/config/environment.py`; code reads them through `EnvVar.get()`.",
            environment_vars(),
        ),
    ]
    out = [
        "<!-- Generated by scripts/gen_settings_docs.py from agentflow_core/config/. Do not edit; run the script. -->",
        "",
        "# Configuration reference",
        "",
        "Every environment variable AgentFlow Core reads, generated from `agentflow_core/config/`. "
        "Boolean flags also show their kind and, for rollout flags, the release by which they are removed "
        "(`agentflow_core/config/flag_registry.py`, rulebook CFG-4).",
        "",
        "Flag kinds: **rollout** (temporary cutover position, removed by the listed release), **operational** "
        "(per-process toggle), **capability** (deployment opts in or out), **development** (local or test only; "
        "refused or ignored in production-like environments), **vendor** (read by a third-party SDK).",
        "",
    ]
    documented: set[str] = set()
    for title, intro, entries in groups:
        entries = [entry for entry in entries if entry.name not in documented]
        documented.update(entry.name for entry in entries)
        out += [
            f"## {title}",
            "",
            intro,
            "",
            "| Variable | Type | Default | Flag | Description |",
            "|---|---|---|---|---|",
        ]
        for entry in sorted(entries, key=lambda e: e.name):
            flag = FLAGS.get(entry.name)
            flag_cell = "" if flag is None else flag.kind + (f", remove by {flag.remove_by}" if flag.remove_by else "")
            out.append(
                f"| `{entry.name}` | {_cell(entry.parsed_as)} | `{_cell(entry.default)}` | {flag_cell} | "
                f"{_cell(entry.description or (flag.reason if flag else ''))} |"
            )
        out.append("")
    return "\n".join(out)


STALE_FIX = f"Run `python scripts/gen_settings_docs.py` and commit {OUTPUT.relative_to(ROOT)}."


def is_current(output: Path = OUTPUT) -> bool:
    """The committed reference equals what ``render()`` generates (rule CFG-1/config-reference)."""
    return output.is_file() and output.read_text(encoding="utf-8") == render()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if the committed reference is out of date")
    args = parser.parse_args(argv)
    if args.check:
        if not is_current():
            print(f"{OUTPUT.relative_to(ROOT)} is out of date (CFG-1). {STALE_FIX}")
            return 1
        print(f"{OUTPUT.relative_to(ROOT)} is up to date.")
        return 0
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
