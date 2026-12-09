"""TEST-1/test-docs: the contributor test docs are generated from, and only name, markers and paths that exist.

``tests/README.md`` is the canonical test guide. Its marker table and directory table are generated from the
registered pytest markers (``pyproject.toml``), the CI selection (``scripts/run_ci_tests.sh``,
``scripts/ci_test_sharding.py``) and the directories under ``tests/``; the Cursor/Claude testing rule carries the
same directory tree. ``scripts/gen_test_docs.py`` rewrites the generated blocks. Every marker, ``tests/`` or
``scripts/`` path, workflow and ``make`` target the test docs name must exist.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "TEST-1/test-docs"
README = "tests/README.md"
CURSOR_RULE = ".cursor/rules/05-testing-and-ops.mdc"
CONTRIBUTING = "CONTRIBUTING.md"
DOCS = (README, CURSOR_RULE, CONTRIBUTING)
GENERATOR = "scripts/gen_test_docs.py"

# What each directory under tests/ holds. A directory that holds Python but is missing here, or an entry whose
# directory is gone, fails the rule, so the generated tables always match `ls tests`.
DIRECTORIES: dict[str, str] = {
    "api": "HTTP/API behaviour through an ASGI client; a few tests need a live server",
    "component": "one subsystem with controlled dependencies; no services",
    "e2e": "user journeys against a live server or real providers",
    "fixtures": "shared fixtures and test data",
    "integration": "several AgentFlow components against PostgreSQL and Redis",
    "performance": "benchmarks and concurrency budgets",
    "release": "release tooling (unittest), also run by alpha-release.yml",
    "security": "authentication, tenant isolation and permission checks",
    "stack_e2e": "black-box HTTP suite against scripts/stack_e2e.sh, run by stack-e2e.yml",
    "system": "live journeys against real providers",
    "unit": "pure Python behaviour; no services",
    "utils": "test helpers and data factories",
}
# Directories named in the docs that are ignored output, not source.
IGNORED_OUTPUT_DIRECTORIES = frozenset({"results"})
# Markers that pytest or its plugins register; pyproject registers the rest.
PLUGIN_MARKERS = frozenset(
    {
        "allow_hosts",
        "asyncio",
        "disable_socket",
        "enable_socket",
        "filterwarnings",
        "parametrize",
        "skip",
        "skipif",
        "timeout",
        "usefixtures",
        "xfail",
    }
)

_BEGIN = "<!-- generated:{name} by scripts/gen_test_docs.py; do not edit -->"
_END = "<!-- /generated:{name} -->"


@dataclass(frozen=True)
class Marker:
    name: str
    description: str


@dataclass(frozen=True)
class Selection:
    """How blocking CI selects tests: the parallel (service-free) roots, the serial-only markers and the default
    deselected markers."""

    parallel_roots: frozenset[str]
    serial_markers: frozenset[str]
    deselected_markers: frozenset[str]


def registered_markers(root: Path) -> list[Marker]:
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    markers = []
    for entry in config["tool"]["pytest"]["ini_options"]["markers"]:
        head, _, description = entry.partition(":")
        markers.append(Marker(name=head.split("(")[0].strip(), description=description.strip()))
    return markers


def _module_constant(source: str, name: str) -> frozenset:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            value = node.value
            if isinstance(value, ast.Call) and value.args:  # frozenset({...})
                value = value.args[0]
            return frozenset(ast.literal_eval(value))
    raise ValueError(f"{name} is not a module-level constant")


def ci_selection(root: Path) -> Selection:
    sharding = (root / "scripts" / "ci_test_sharding.py").read_text(encoding="utf-8")
    runner = (root / "scripts" / "run_ci_tests.sh").read_text(encoding="utf-8")
    expression = re.search(r'CI_TEST_MARK_EXPRESSION="\$\{CI_TEST_MARK_EXPRESSION:-([^}"]*)\}"', runner)
    if expression is None:
        raise ValueError("scripts/run_ci_tests.sh no longer sets a default CI_TEST_MARK_EXPRESSION")
    return Selection(
        parallel_roots=frozenset("/".join(parts) for parts in _module_constant(sharding, "PARALLEL_TEST_ROOTS")),
        serial_markers=_module_constant(sharding, "SERIAL_MARKERS"),
        deselected_markers=frozenset(re.findall(r"\bnot\s+(\w+)", expression.group(1))),
    )


def test_directories(root: Path) -> list[str]:
    """Directories directly under tests/ that hold Python source (ignored output directories hold none)."""
    return sorted(
        path.name
        for path in (root / "tests").iterdir()
        if path.is_dir() and path.name != "__pycache__" and any(path.rglob("*.py"))
    )


def _module_markers(path: Path) -> set[str]:
    """Markers a test module applies to every test through ``pytestmark``."""
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
            return set(_MARK_DECORATOR.findall(ast.unparse(node.value)))
    return set()


def _lane(root: Path, directory: str, selection: Selection) -> str:
    modules = sorted((root / "tests" / directory).rglob("test_*.py"))
    if not modules:
        return "helpers; no tests"
    if f"tests/{directory}" in selection.parallel_roots:
        return "unit shards; no services"
    if all(_module_markers(module) & selection.deselected_markers for module in modules):
        return "none: every module is deselected by marker"
    return "database-security shards; PostgreSQL and Redis"


def render_blocks(root: Path) -> dict[str, dict[str, str]]:
    """Generated block bodies, per document and block name."""
    selection = ci_selection(root)
    directories = [name for name in test_directories(root) if name in DIRECTORIES]
    deselected = ", ".join(f"`{name}`" for name in sorted(selection.deselected_markers))
    marker_rows = []
    for marker in registered_markers(root):
        if marker.name in selection.deselected_markers:
            effect = "deselected by default (`scripts/run_ci_tests.sh`)"
        elif marker.name in selection.serial_markers:
            effect = "database-security shards only; rejected under the unit-shard directories"
        else:
            effect = "selected wherever the test lives"
        marker_rows.append(f"| `{marker.name}` | {marker.description} | {effect} |")
    markers = "\n".join(
        [
            "Registered in `pyproject.toml` (`--strict-markers` rejects any other). Blocking CI runs "
            f"`-m` with {deselected} excluded.",
            "",
            "| Marker | Meaning | Blocking CI |",
            "|---|---|---|",
            *marker_rows,
        ]
    )
    directory_table = "\n".join(
        [
            "| Directory | Holds | Blocking CI lane |",
            "|---|---|---|",
            *(f"| `tests/{name}/` | {DIRECTORIES[name]} | {_lane(root, name, selection)} |" for name in directories),
        ]
    )
    width = max(len(name) for name in directories) + 2
    tree = "\n".join(
        ["```", "tests/", *(f"  {name + '/':<{width}}  # {DIRECTORIES[name]}" for name in directories), "```"]
    )
    return {
        README: {"test-markers": markers, "test-directories": directory_table},
        CURSOR_RULE: {"test-tree": tree},
    }


def _block_pattern(name: str) -> re.Pattern[str]:
    return re.compile(re.escape(_BEGIN.format(name=name)) + r"\n(?:.*?\n)?" + re.escape(_END.format(name=name)), re.S)


def regenerate(text: str, blocks: dict[str, str]) -> str:
    """``text`` with each generated block replaced by its rendering; a missing block raises."""
    for name, body in blocks.items():
        pattern = _block_pattern(name)
        if not pattern.search(text):
            raise ValueError(f"missing generated block {_BEGIN.format(name=name)}")
        text = pattern.sub(lambda _m, n=name, b=body: f"{_BEGIN.format(name=n)}\n{b}\n{_END.format(name=n)}", text)
    return text


_MARK_EXPRESSION = re.compile(r"""\s-m\s+(["'])(.+?)\1""")
_MARK_DECORATOR = re.compile(r"pytest\.mark\.(\w+)")
_PATH = re.compile(r"(?<![\w./-])((?:tests|scripts|\.github/workflows)/[\w./-]*[\w/])")
_MAKE_COMMAND = re.compile(r"^\s*make ([a-z][\w-]*)")
_MAKE_SPAN = re.compile(r"`make ([a-z][\w-]*)")
_EXPRESSION_WORDS = frozenset({"and", "or", "not"})


def makefile_targets(root: Path) -> set[str]:
    makefile = (root / "Makefile").read_text(encoding="utf-8")
    targets = set(re.findall(r"^([A-Za-z0-9_-]+):", makefile, re.M))
    for variable, value in re.findall(r"^([A-Z_]+) := (.*)$", makefile, re.M):
        if re.search(rf"^\$\({variable}\):", makefile, re.M):  # static pattern rules: $(UNIT_SHARD_TARGETS): ...
            targets.update(value.split())
    return targets


def unresolved_references(root: Path, text: str, markers: set[str]) -> Iterator[tuple[int, str]]:
    """``(line, problem)`` for every marker, path or make target in ``text`` that does not exist.

    ``-m`` expressions count on ``pytest`` command lines. ``make`` targets count in code: a fenced line that starts
    with ``make`` or a `` `make ...` `` span.
    """
    targets = makefile_targets(root)
    in_fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        for match in _MARK_EXPRESSION.finditer(line) if "pytest" in line else ():
            for word in re.findall(r"\w+", match.group(2)):
                if word not in _EXPRESSION_WORDS and word not in markers:
                    yield number, f"`-m` names marker `{word}`, which pyproject.toml does not register"
        for match in _MARK_DECORATOR.finditer(line):
            if match.group(1) not in markers and match.group(1) not in PLUGIN_MARKERS:
                yield number, f"`pytest.mark.{match.group(1)}` is not a registered marker"
        for match in _PATH.finditer(line):
            reference = match.group(1).rstrip("/.")
            parts = reference.split("/")
            if parts[0] == "tests" and len(parts) > 1 and parts[1] in IGNORED_OUTPUT_DIRECTORIES:
                continue
            if not (root / reference).exists():
                yield number, f"`{reference}` does not exist"
        commands = _MAKE_SPAN.findall(line)
        if in_fence:
            commands += _MAKE_COMMAND.findall(line)
        for target in commands:
            if target not in targets:
                yield number, f"`make {target}` is not a Makefile target"


def problems(root: Path) -> Iterator[tuple[str, int, str]]:
    """``(path, line, message)`` for every stale generated block or unresolved reference in the test docs."""
    known = set(DIRECTORIES)
    present = set(test_directories(root))
    for name in sorted(present - known):
        yield README, 0, f"tests/{name}/ is not described: add it to DIRECTORIES in rules/test_1_test_docs.py"
    for name in sorted(known - present):
        yield README, 0, f"tests/{name}/ no longer exists: remove it from DIRECTORIES in rules/test_1_test_docs.py"
    markers = {marker.name for marker in registered_markers(root)}
    for path, blocks in render_blocks(root).items():
        text = (root / path).read_text(encoding="utf-8")
        try:
            fresh = regenerate(text, blocks)
        except ValueError as exc:
            yield path, 0, str(exc)
            continue
        if fresh != text:
            yield path, 0, f"generated block is stale: run `python {GENERATOR}`"
    for path in DOCS:
        text = (root / path).read_text(encoding="utf-8")
        for line, message in unresolved_references(root, text, markers):
            yield path, line, message


def run(repo: Repo) -> Iterator[Finding]:
    for path, line, message in problems(repo.root):
        yield Finding(_ID, path, line, message, key=f"{path}:{message}")


RULE = Rule(
    id=_ID,
    title="test docs name a marker, directory, script or make target that does not exist",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=Scope(include=(*DOCS, "pyproject.toml", "Makefile", "scripts/**", "tests/**")),
    fix=(
        f"Run `python {GENERATOR}` after changing pytest markers, CI selection or tests/ directories, and describe a "
        "new directory in DIRECTORIES. Name only registered markers, existing paths and Makefile targets in "
        f"{', '.join(DOCS)}."
    ),
    example=README,
    rationale=(
        "Contributors and agents copy commands and markers from these docs. A marker that is not registered fails "
        "under --strict-markers, and a directory or gate that does not exist sends tests where CI never runs them."
    ),
)
