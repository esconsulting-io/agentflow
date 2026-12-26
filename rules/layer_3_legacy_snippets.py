"""Reject obsolete Core imports in copyable documentation and example code."""

import ast
from collections.abc import Iterator
import re
from textwrap import dedent

from agentflow_core._legacy_names import EXACT, MOVED
from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import ROOT, Repo
from scripts.move_to_agentflow_core import destination

_ID = "LAYER-3/legacy-snippets"
_SCOPE = Scope(
    include=("docs/**/*.md", "docs/**/*.mdx", "examples/**"),
    # The generated rulebook reproduces intentionally failing fixtures and frozen migration imports.
    exclude=("docs/engineering/rules.md",),
    suffixes=(),
)
_HISTORY = re.compile(r"(?:^|/)(?:changelog|release[-_]history)(?:/|\.mdx?$)", re.IGNORECASE)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE = re.compile(r"(`+)(.+?)\1")
_MODULE = r"\w+(?:\.\w+)*"
# Shell commands, dynamic imports, and illustrative fragments that aren't complete Python programs.
_EXPLICIT = re.compile(
    rf"""(?:\bfrom\s+(?={_MODULE}\s+import\b)|(?:^|[;>]\s*)import\s+|\b(?:import_module|__import__)\(\s*['"]|\s-m\s+)({_MODULE})""",
)
_DOTTED = re.compile(rf"(?<![\w./])((?:{'|'.join(sorted(MOVED))})\.({_MODULE}))")
_SCRIPT = re.compile(r"(?<![\w./])scripts/(\w+)\.py\b")


def _snippets(text: str) -> Iterator[tuple[int, str]]:
    """Keep source line numbers, including for indented Mintlify steps and unlabeled fences."""
    fence = ""
    lines: list[str] = []
    first = 1
    for number, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"^\s*(?:> ?)+", "", line) if line.lstrip().startswith("> ") else line
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                yield first, dedent("\n".join(lines))
                lines.clear()
                fence = ""
            else:
                lines.append(line)
        elif match := _FENCE.match(line):
            fence = match[1]
            first = number + 1
        elif line.startswith(("    ", "\t")):
            yield number, line.lstrip()
        else:
            for inline in _INLINE.finditer(line):
                yield number, inline[2]
    if lines:
        yield first, dedent("\n".join(lines))


def _imports(code: str) -> Iterator[tuple[int, str]]:
    # Parse real imports to catch aliases, continuations and mixed lists like "from scripts import ...".
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    if tree:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.lineno, alias.name
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                yield node.lineno, node.module
                for alias in node.names:
                    name = f"{node.module}.{alias.name}"
                    if name in EXACT:
                        yield alias.lineno, name
    for number, line in enumerate(code.splitlines(), 1):
        for match in _EXPLICIT.finditer(line.lstrip()):
            yield number, match[1]
        for match in _DOTTED.finditer(line):
            # Bare dotted names can also be data (tools.started), SDK calls or app.state.
            name = match[1]
            root, child, *_ = name.split(".")
            package = ROOT.joinpath(*destination(f"{root}.{child}").split("."))
            if root == "framework" or name in EXACT or package.is_dir() or package.with_suffix(".py").is_file():
                yield number, name


def run(repo: Repo) -> Iterator[Finding]:
    for path in repo.files(_SCOPE):
        if _HISTORY.search(path):
            continue
        try:
            text = repo.source(path).source
        except UnicodeDecodeError:  # Binary example assets.
            continue
        snippets = _snippets(text) if path.endswith((".md", ".mdx")) else [(1, text)]
        for first, code in snippets:
            for line, name in sorted(set(_imports(code))):
                target = destination(name)
                if target != name:
                    yield Finding(_ID, path, first + line - 1, f"Replace {name} with {target}")
            for line, source in enumerate(code.splitlines(), first):
                if re.search(r"(?<![\w.])main:app\b", source):
                    yield Finding(_ID, path, line, f"Replace main:app with {EXACT['main']}:app")
                for match in _SCRIPT.finditer(source):
                    if target := EXACT.get(f"scripts.{match[1]}"):
                        yield Finding(_ID, path, line, f"Replace {match[0]} with {target.replace('.', '/')}.py")


RULE = Rule(
    id=_ID,
    title="Documentation or example uses a legacy Core module",
    detector=Script(run),
    scope=_SCOPE,
    waivers="none",
    fix="Use the indicated agentflow_core path. Extension authors should import only public extension APIs.",
    example="docs/guides/extending-agentflow.mdx",
    rationale="Copied examples should work without the old top-level packages.",
)
