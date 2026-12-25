"""AF-3/icon-contract: a bundled producer emits an icon outside the UI icon wire contract (``UI_ICON_KEYS``)."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
import runpy

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "AF-3/icon-contract"
CONTRACT = "agentflow_core/ui_icon_contract.py"
PYTHON_PRODUCERS = Scope(
    include=(
        "agentflow_core/**",
        "agentflow_core/bundled/agents/**",
        "agentflow_core/app/**",
        "agentflow_core/bundled/artifacts/**",
        "agentflow_core/config/**",
        "agentflow_core/bundled/connection_providers/**",
        "agentflow_core/bundled/content_packs/**",
        "examples/**",
        "agentflow_core/**",
        "toolkits/**",
        "agentflow_core/bundled/tools/**",
    ),
    exclude=("**/__pycache__/**", "agentflow_core/scripts/**", "agentflow_core/migrations/**"),
)
YAML_PRODUCERS = Scope(
    include=("agentflow_core/bundled/content_packs/**", "examples/**", "agentflow_core/bundled/knowledge_bases/**"),
    exclude=("**/__pycache__/**", "agentflow_core/scripts/**", "agentflow_core/migrations/**"),
    suffixes=(".yaml", ".yml"),
)
_YAML_NULL = "tag:yaml.org,2002:null"


def _literal_strings(node: ast.AST) -> Iterable[tuple[str, int]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value, node.lineno
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _literal_strings(value)
    elif isinstance(node, ast.IfExp):
        yield from _literal_strings(node.body)
        yield from _literal_strings(node.orelse)
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg == "default":
                yield from _literal_strings(keyword.value)


def _target_is_icon(target: ast.AST) -> bool:
    if isinstance(target, ast.Name):
        return target.id == "icon" or target.id.endswith(("_ICON", "_icon"))
    if isinstance(target, ast.Attribute):
        return target.attr == "icon"
    return False


def _python_icon_literals(tree: ast.Module) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "icon":
                    yield from _literal_strings(keyword.value)

        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "icon":
                    yield from _literal_strings(value)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            positional_args = [*node.args.posonlyargs, *node.args.args]
            default_args = positional_args[-len(node.args.defaults) :] if node.args.defaults else []
            for argument, default in zip(default_args, node.args.defaults, strict=True):
                if argument.arg == "icon":
                    yield from _literal_strings(default)
            for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if argument.arg == "icon" and default is not None:
                    yield from _literal_strings(default)

        if isinstance(node, ast.Assign) and any(_target_is_icon(target) for target in node.targets):
            yield from _literal_strings(node.value)
        if isinstance(node, ast.AnnAssign) and _target_is_icon(node.target) and node.value is not None:
            yield from _literal_strings(node.value)


def _yaml_icon_literals(node: Node, visited: set[int]) -> Iterable[tuple[str, int]]:
    if id(node) in visited:
        return
    visited.add(id(node))
    if isinstance(node, MappingNode):
        for key, value in node.value:
            if (
                isinstance(key, ScalarNode)
                and key.value == "icon"
                and isinstance(value, ScalarNode)
                and value.tag != _YAML_NULL
            ):
                yield value.value, value.start_mark.line + 1
            yield from _yaml_icon_literals(value, visited)
    elif isinstance(node, SequenceNode):
        for value in node.value:
            yield from _yaml_icon_literals(value, visited)


def _producer_icons(repo: Repo) -> Iterator[tuple[str, int, str]]:
    for path in repo.files(PYTHON_PRODUCERS):
        file = repo.source(path)
        if "icon" not in file.source.lower():  # Every producer names an icon; parse only the files that can be one.
            continue
        for icon, line in _python_icon_literals(file.tree):
            yield path, line, icon
    for path in repo.files(YAML_PRODUCERS):
        for document in yaml.compose_all((repo.root / path).read_text(encoding="utf-8"), Loader=yaml.SafeLoader):
            if document is not None:
                for icon, line in _yaml_icon_literals(document, set()):
                    yield path, line, icon


def run(repo: Repo) -> Iterator[Finding]:
    approved = runpy.run_path(str(repo.root / CONTRACT))["UI_ICON_KEYS"]
    for path, line, icon in sorted({hit for hit in _producer_icons(repo) if hit[2] not in approved}):
        yield Finding(_ID, path, line, f"unsupported icon {icon!r}")


RULE = Rule(
    id=_ID,
    title="icon outside the UI icon wire contract",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=PYTHON_PRODUCERS,
    fix=(
        "Emit an exact `UI_ICON_KEYS` key from agentflow_core/ui_icon_contract.py; never normalize or alias it. A new "
        "key is a contract change every client must render."
    ),
    example="agentflow_core/ui_icon_contract.py",
    rationale="Clients map each icon key to a glyph; a key outside the contract renders as nothing or the wrong glyph.",
)
