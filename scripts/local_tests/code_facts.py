"""What one Python source file defines, and which names each part of it uses. ``selection.py`` follows these names."""

from __future__ import annotations

import ast
import copy
from dataclasses import dataclass, field
import hashlib
import re

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_WITH_UNDERSCORE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+")
_AFTER_SQL_KEYWORD = re.compile(r"\b(?i:from|into|update|table|join)\s+\"?([a-z][a-z0-9_]+)")
# Longer strings are prose or SQL, not the name of something to patch or look up.
_LONGEST_REFERENCE = 200


@dataclass(frozen=True)
class Code:
    """A function body, or a statement that runs when the file is loaded.

    ``owner`` is the function's qualified name, or the class or function the statement belongs to ("" for the module).
    """

    owner: str
    is_function: bool
    digest: str
    binds: frozenset[str]
    uses: frozenset[str]

    @property
    def declares_class(self) -> bool:
        return not self.is_function and self.binds == {self.owner.rpartition(".")[2]}


@dataclass
class File:
    functions: dict[str, Code] = field(default_factory=dict)
    statements: list[Code] = field(default_factory=list)
    # Module, name ("" for the module itself), and the name it is bound to.
    imports: set[tuple[str, str, str]] = field(default_factory=set)
    # Words in strings that can name a database table, with the function or class around them.
    words: set[tuple[str, str]] = field(default_factory=set)

    @property
    def code(self) -> list[Code]:
        return [*self.functions.values(), *self.statements]


def _names(node: ast.AST) -> tuple[str, ...]:
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.arg(arg=name):
            return (name,)
        case ast.alias(name=name, asname=bound):
            return (bound or name.rpartition(".")[2],)
        case ast.Constant(value=str(text)) if len(text) < _LONGEST_REFERENCE:
            return tuple(part for part in re.split(r"[.:]", text) if _IDENTIFIER.match(part))
    return ()


def _uses(*nodes: ast.AST) -> frozenset[str]:
    return frozenset(name for node in nodes for child in ast.walk(node) for name in _names(child))


def _digest(*nodes: ast.AST) -> str:
    return hashlib.sha256("".join(ast.dump(node) for node in nodes).encode()).hexdigest()


class _Reader:
    def __init__(self, module: str, is_package: bool) -> None:
        self.file = File()
        self.package = module if is_package else module.rpartition(".")[0]

    def note_imports(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.file.imports.add((alias.name, "", alias.asname or alias.name.partition(".")[0]))
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = self.package.split(".")
                    base = ".".join([*parts[: len(parts) - node.level + 1], *filter(None, [base])])
                for alias in node.names:
                    self.file.imports.add((base, alias.name, alias.asname or alias.name))

    def note_words(self, node: ast.AST, owner: str, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            name, inside = owner, in_function
            if isinstance(child, (*_FUNCTIONS, ast.ClassDef)) and not in_function:
                name = f"{owner}.{child.name}" if owner else child.name
                inside = isinstance(child, _FUNCTIONS)
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                words = [*_WITH_UNDERSCORE.findall(child.value), *_AFTER_SQL_KEYWORD.findall(child.value)]
                self.file.words.update((word, name) for word in words)
            self.note_words(child, name, inside)

    def statement(self, node: ast.stmt, owner: str, binds: frozenset[str] | None = None) -> None:
        if binds is None:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                binds = frozenset(alias.asname or alias.name.partition(".")[0] for alias in node.names)
            else:
                stores = (c for c in ast.walk(node) if isinstance(c, ast.Name) and isinstance(c.ctx, ast.Store))
                binds = frozenset(store.id for store in stores)
        self.file.statements.append(Code(owner, False, _digest(node), binds, _uses(node)))

    def body(self, nodes: list[ast.stmt], owner: str) -> None:
        prefix = f"{owner}." if owner else ""
        for node in nodes:
            if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
                name = prefix + node.name
                body, node.body = node.body, []
                self.statement(node, name, frozenset({node.name}))  # decorators, defaults and bases run at load time
                if isinstance(node, ast.ClassDef):
                    self.body(body, name)
                else:
                    self.function(name, body)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                if isinstance(node, ast.If):
                    self.statement(ast.Expr(node.test), owner)
                blocks = [getattr(node, block, []) for block in ("body", "orelse", "finalbody")]
                blocks += [handler.body for handler in getattr(node, "handlers", [])]
                for block in blocks:
                    self.body(block, owner)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:  # each name on its own, so that adding one does not change the others
                    single = copy.copy(node)
                    single.names = [alias]
                    self.statement(single, owner)
            else:
                self.statement(node, owner)

    def function(self, name: str, body: list[ast.stmt]) -> None:
        """Functions inside it count as its own code: whoever enters those entered this one first."""
        digest, uses = _digest(*body), _uses(*body)
        if before := self.file.functions.get(name):  # an overload, or a property and its setter
            digest, uses = before.digest + digest, before.uses | uses
        self.file.functions[name] = Code(name, True, digest, frozenset(), uses)


def _parse(source: str) -> ast.Module:
    """The same tree on every Python, because the map is recorded on 3.12 and compared on 3.11.

    3.12 gives functions and classes ``type_params``, and ends a nested format such as ``f"{a:{b}}"`` with an empty
    string.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if getattr(node, "type_params", None) == []:
            del node.type_params  # type: ignore[attr-defined]
        if isinstance(node, ast.JoinedStr):
            node.values = [value for value in node.values if not isinstance(value, ast.Constant) or value.value]
    return tree


def read(source: str, module: str = "", *, is_package: bool = False) -> File:
    """Raises ``SyntaxError`` when ``source`` is not valid Python."""
    tree = _parse(source)
    reader = _Reader(module, is_package)
    reader.note_imports(tree)
    reader.note_words(tree, "", False)
    reader.body(tree.body, "")
    return reader.file


def module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def read_path(path: str, source: str) -> File:
    return read(source, module_name(path), is_package=path.endswith("/__init__.py"))
