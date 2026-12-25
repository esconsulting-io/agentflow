"""MIG-6: a new revision drops nothing the latest stable release still maps, and says why it is incompatible.

During a deploy the previous release keeps serving while the new one rolls in, and self-hosters upgrade from the
latest stable release. A revision that drops (or renames away) a table or column that release still maps breaks it
mid-deploy, and must be marked ``backward_compatible = False`` (maintenance downtime). Waiting one stable release makes
the same drop compatible: once a stable release no longer maps the object, no serving code names it. #3276 (revision
0480) dropped three tables' legacy lifecycle columns seven hours after the change that stopped using them, while
v0.8.0 still mapped all six.

Both rules read only revisions this branch adds under ``migrations/versions/`` (``git diff`` against the merge base);
merged history is exempt.

- MIG-6/drop-before-stable: every table or column the revision's ``upgrade()`` drops or renames away (``op.drop_*``,
  ``op.rename_table``, ``op.alter_column(new_column_name=)``, and ``DROP TABLE`` / ``ALTER TABLE ... DROP [COLUMN]`` /
  ``RENAME`` SQL, with f-strings resolved over loops on module-level literal tuples) must not be mapped by the latest
  stable tag (newest ``vX.Y.Z``, no pre-release suffix). "Mapped" means the tag's ORM models (``__tablename__``
  classes, their mixins, ``Table(...)`` declarations) or its ``migrations/schema_contract.py`` list it. The tag's files
  are read with ``git show <tag>:<path>``; a clone without the tag fetches it, and a drop the rule cannot resolve or a
  tag it cannot read fails rather than passing. Stable releases cut before Core moved repository are in
  ``release-history/legacy-releases.json``: their tags are only in the legacy repository, so the rule reads the
  ``main`` commit the ledger records with a byte-identical tree (``main_commit``) instead.
  A table listed in ``RETIRED_TABLES`` (``agentflow_core/database/sql_managed_schema.py``) is not mapped unless
  an ORM class names it or the schema contract lists it: its ``Table(...)`` shape is kept only so the schema-drift
  check matches the database, and DATA-6/unreferenced-table already holds that no application code names it.
  A revision may instead declare ``compatible_after = "<revision>"``: an already merged core revision that is an
  ancestor of it. The drops are then checked against the commit that added that revision's file rather than the
  stable tag, and at deploy ``pending_revisions`` reports the revision as backward compatible only on a database that
  had already applied the named revision (``agentflow_core/extensions/migrations.py``). A database still behind it is
  being served by a release that predates the unmapping, so that deploy runs in strict maintenance. Merging the drop
  never waits for a release; each database decides at deploy.
- MIG-6/incompatible-reason: a revision that declares ``backward_compatible = False`` also declares a module-level
  ``incompatible_reason = "..."`` string that says why expand/contract is not possible and names who approved it
  (``approved by <name>``).
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache
import json
from pathlib import Path
import re
import subprocess

from rules.engine.api import PRODUCTION, Finding, Rule, Scope, Script
from rules.engine.repo import Repo

DROP = "MIG-6/drop-before-stable"
REASON = "MIG-6/incompatible-reason"

VERSIONS = "agentflow_core/migrations/versions"
SCOPE = Scope(include=(f"{VERSIONS}/*.py",))
CONTRACT = "agentflow_core/migrations/schema_contract.py"
SQL_MANAGED = "agentflow_core/database/sql_managed_schema.py"
RETIRED_TABLES = "RETIRED_TABLES"
STABLE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
LEDGER = "release-history/legacy-releases.json"
_SHA = re.compile(r"[0-9a-f]{40}")
WHEN = "after a stable release that no longer maps it"
COMPATIBLE_AFTER = "compatible_after"

# A rendered string part the rule could not resolve (a variable it cannot evaluate statically).
_UNKNOWN = "__mig6_unresolved__"
_NAME = r'(?:"?\w+"?\.)?"?(\w+)"?'
_SQL_DROP_TABLE = re.compile(
    r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?P<names>[\w.\"]+(?:\s*,\s*[\w.\"]+)*)", re.IGNORECASE
)
_SQL_ALTER_TABLE = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _NAME + r"(?P<body>[^;]*)", re.IGNORECASE
)
_SQL_DROP_COLUMN = re.compile(r"\bDROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?\"?(\w+)\"?", re.IGNORECASE)
_SQL_RENAME_COLUMN = re.compile(r"\bRENAME\s+(?:COLUMN\s+)?\"?(\w+)\"?\s+TO\b", re.IGNORECASE)
# ALTER TABLE ... DROP <keyword> / RENAME <keyword> TO forms that do not remove a column.
_NOT_COLUMNS = frozenset({"constraint", "default", "not", "identity", "expression", "column", "to", "trigger"})
_APPROVED = re.compile(r"\bapproved\s+by\s*:?\s*(?P<who>[\w@.\-]+)", re.IGNORECASE)
_MIN_REASON = 40  # characters of explanation besides the approval


# ------------------------------------------------------------------------------------------ what is dropped


@dataclass(frozen=True, order=True)
class Drop:
    """A table (``column`` is None) or column the revision removes; ``unresolved`` names what could not be read."""

    line: int
    table: str
    column: str | None = None
    unresolved: str = ""

    @property
    def label(self) -> str:
        return f"{self.table}.{self.column}" if self.column is not None else f"table {self.table}"


Env = dict[str, object]


def _literal(node: ast.expr | None) -> object:
    try:
        return ast.literal_eval(node) if node is not None else None
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def module_assignments(tree: ast.Module) -> dict[str, ast.expr]:
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    return values


class _Opaque:
    """A value the rule does not evaluate (``sa.Text()``), kept so tuples around it still unpack."""


_OPAQUE = _Opaque()


def _partial(node: ast.expr) -> object:
    """A literal with every non-literal leaf replaced by ``_OPAQUE``: loops over ``(("name", sa.Text()), ...)``
    still bind their string parts."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Tuple | ast.List):
        return tuple(_partial(element) for element in node.elts)
    return _OPAQUE


def _constants(tree: ast.Module) -> Env:
    found: Env = {}
    for name, value in module_assignments(tree).items():
        partial = _partial(value)
        if partial is not _OPAQUE:
            found[name] = partial
    return found


def _value(node: ast.expr, env: Env) -> object:
    if isinstance(node, ast.Name):
        return env.get(node.id)
    partial = _partial(node)
    return None if partial is _OPAQUE else partial


def _render(node: ast.expr, env: Env) -> str | None:
    """The string ``node`` builds, with unknown parts as ``_UNKNOWN``; None when it is not a string expression."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue):
                resolved = _value(value.value, env)
                parts.append(resolved if isinstance(resolved, str) else _UNKNOWN)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _render(node.left, env), _render(node.right, env)
        if left is not None or right is not None:
            return (left if left is not None else _UNKNOWN) + (right if right is not None else _UNKNOWN)
        return None
    if isinstance(node, ast.Name):
        resolved = env.get(node.id)
        return resolved if isinstance(resolved, str) else None
    return None


def _identifier(raw: str) -> str:
    return raw.strip().strip('"').rsplit(".", 1)[-1].strip('"').lower()


def _sql_drops(line: int, text: str) -> Iterator[Drop]:
    for match in _SQL_DROP_TABLE.finditer(text):
        for raw in match.group("names").split(","):
            yield Drop(line, _identifier(raw))
    for match in _SQL_ALTER_TABLE.finditer(text):
        table = match.group(1).lower()
        body = match.group("body")
        for column in _SQL_DROP_COLUMN.findall(body):
            if column.lower() not in _NOT_COLUMNS:
                yield Drop(line, table, column.lower())
        for column in _SQL_RENAME_COLUMN.findall(body):
            if column.lower() not in _NOT_COLUMNS:
                yield Drop(line, table, column.lower())
        if re.search(r"\bRENAME\s+TO\b", body, re.IGNORECASE):
            yield Drop(line, table)


def _call_name(node: ast.Call) -> tuple[str, str]:
    """(receiver, method) of ``receiver.method(...)``, or ("", name) for a bare call."""
    func = node.func
    if isinstance(func, ast.Attribute):
        receiver = func.value.id if isinstance(func.value, ast.Name) else ""
        return receiver, func.attr
    return "", getattr(func, "id", "")


def _arg(node: ast.Call, index: int, keyword: str) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg == keyword:
            return kw.value
    return node.args[index] if len(node.args) > index else None


def _keyword(node: ast.Call, keyword: str) -> ast.expr | None:
    return next((kw.value for kw in node.keywords if kw.arg == keyword), None)


def _name_arg(node: ast.Call, index: int, keyword: str, env: Env) -> str | None:
    """The argument as an identifier; ``_UNKNOWN`` when it is there but cannot be read; None when absent."""
    arg = _arg(node, index, keyword)
    if arg is None:
        return None
    rendered = _render(arg, env)
    return rendered.lower() if rendered is not None and _UNKNOWN not in rendered else _UNKNOWN


def _op_drops(node: ast.Call, env: Env) -> Iterator[Drop]:
    receiver, method = _call_name(node)
    batch_table = env.get(f"__batch__:{receiver}") if receiver else None
    line = node.lineno
    if isinstance(batch_table, str):
        # with op.batch_alter_table("t") as batch_op: batch_op.drop_column("c")
        renames = method == "alter_column" and _keyword(node, "new_column_name") is not None
        if method == "drop_column" or renames:
            column = _name_arg(node, 0, "column_name", env)
            if column is not None:
                yield Drop(line, batch_table, column)
        return
    if receiver != "op":
        return
    if method == "drop_table":
        table = _name_arg(node, 0, "table_name", env)
        if table is not None:
            yield Drop(line, table)
    elif method == "rename_table":
        table = _name_arg(node, 0, "old_table_name", env)
        if table is not None:
            yield Drop(line, table)
    elif method == "drop_column" or (method == "alter_column" and _keyword(node, "new_column_name") is not None):
        table = _name_arg(node, 0, "table_name", env)
        column = _name_arg(node, 1, "column_name", env)
        if table is not None and column is not None:
            yield Drop(line, table, column)


def _bind(target: ast.expr, item: object) -> Env | None:
    if isinstance(target, ast.Name):
        return {target.id: item}
    if isinstance(target, ast.Tuple | ast.List) and isinstance(item, tuple | list) and len(item) == len(target.elts):
        bound: Env = {}
        for element, value in zip(target.elts, item, strict=True):
            inner = _bind(element, value)
            if inner is None:
                return None
            bound.update(inner)
        return bound
    return None


class _Walker:
    """Collects drops under every binding of loop variables over module-level literal tuples."""

    def __init__(self, constants: Env) -> None:
        self.constants = constants
        self.drops: set[Drop] = set()

    def statements(self, body: Iterable[ast.stmt], envs: list[Env]) -> None:
        for statement in body:
            self.node(statement, envs)

    def node(self, node: ast.AST, envs: list[Env]) -> None:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return  # a docstring, not SQL
        if isinstance(node, ast.For):
            items = [_value(node.iter, {**self.constants, **env}) for env in envs]
            if all(isinstance(values, tuple | list) for values in items):
                bound = []
                for env, values in zip(envs, items, strict=True):
                    assert isinstance(values, tuple | list)
                    for item in values:
                        binding = _bind(node.target, item)
                        bound.append({**env, **binding} if binding is not None else env)
                self.statements(node.body, bound or envs)
                self.statements(node.orelse, envs)
                return
        if isinstance(node, ast.With):
            inner = []
            for env in envs:
                extended = dict(env)
                for item in node.items:
                    call = item.context_expr
                    if (
                        isinstance(call, ast.Call)
                        and _call_name(call)[1] == "batch_alter_table"
                        and isinstance(item.optional_vars, ast.Name)
                    ):
                        table = _name_arg(call, 0, "table_name", {**self.constants, **env})
                        if table is not None:
                            extended[f"__batch__:{item.optional_vars.id}"] = table
                inner.append(extended)
            self.statements(node.body, inner)
            return
        if isinstance(node, ast.Call):
            for env in envs:
                self.drops.update(_op_drops(node, {**self.constants, **env}))
        if isinstance(node, ast.Constant | ast.JoinedStr | ast.BinOp):
            texts = {_render(node, {**self.constants, **env}) for env in envs}
            if texts != {None}:
                for text in texts:
                    if text is not None:
                        self.drops.update(_sql_drops(node.lineno, text))
                return
        for child in ast.iter_child_nodes(node):
            self.node(child, envs)


def _upgrade_functions(tree: ast.Module) -> list[ast.FunctionDef]:
    """``upgrade()`` and the module-level functions it calls, transitively (never ``downgrade()``)."""
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    found: dict[str, ast.FunctionDef] = {}
    pending = ["upgrade"]
    while pending:
        name = pending.pop()
        function = functions.get(name)
        if function is None or name in found or name == "downgrade":
            continue
        found[name] = function
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                pending.append(node.func.id)
    return list(found.values())


def dropped_objects(tree: ast.Module) -> list[Drop]:
    """Every table and column the revision's upgrade drops or renames away, sorted by line."""
    walker = _Walker(_constants(tree))
    for function in _upgrade_functions(tree):
        walker.statements(function.body, [{}])
    drops = set()
    for drop in walker.drops:
        unknown = [part for part in (drop.table, drop.column) if part is not None and _UNKNOWN in part]
        drops.add(Drop(drop.line, drop.table, drop.column, "name" if unknown else ""))
    return sorted(drops)


# --------------------------------------------------------------------------------------- the stable release


@dataclass
class StableSchema:
    """What one release maps: ORM tables and columns, and the schema contract's registered objects."""

    tag: str
    tables: dict[str, set[str]] = field(default_factory=dict)  # ORM table -> mapped column names
    contract_tables: set[str] = field(default_factory=set)
    contract_columns: set[tuple[str, str]] = field(default_factory=set)
    # RETIRED_TABLES entries with no ORM class: physical shapes kept only for the schema-drift check.
    retired: set[str] = field(default_factory=set)

    def maps(self, drop: Drop) -> str | None:
        """Where this release maps the dropped object, or None."""
        if drop.table in self.retired:
            return CONTRACT if self._in_contract(drop) else None
        if drop.column is None:
            if drop.table in self.tables:
                return "its ORM models"
            if drop.table in self.contract_tables or any(t == drop.table for t, _ in self.contract_columns):
                return CONTRACT
            return None
        if drop.column in self.tables.get(drop.table, set()):
            return "its ORM models"
        if (drop.table, drop.column) in self.contract_columns:
            return CONTRACT
        return None

    def _in_contract(self, drop: Drop) -> bool:
        if drop.column is None:
            return drop.table in self.contract_tables or any(t == drop.table for t, _ in self.contract_columns)
        return (drop.table, drop.column) in self.contract_columns


_COLUMN_CALLS = frozenset({"Column", "mapped_column"})
_WRAPPER_CALLS = frozenset({"deferred", "column_property"})


def _func_name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _column_name(value: ast.expr | None, attribute: str) -> str | None:
    """The database column a class attribute maps, or None when it maps none (relationships, properties)."""
    if not isinstance(value, ast.Call):
        return None
    name = _func_name(value.func)
    if name in _WRAPPER_CALLS and value.args:
        return _column_name(value.args[0], attribute)
    if name not in _COLUMN_CALLS:
        return None
    explicit = _literal(_keyword(value, "name"))
    if isinstance(explicit, str):
        return explicit
    if value.args and isinstance(value.args[0], ast.Constant) and isinstance(value.args[0].value, str):
        return value.args[0].value
    return attribute


def _is_mapped_annotation(annotation: ast.expr) -> bool:
    return isinstance(annotation, ast.Subscript) and _func_name(annotation.value) == "Mapped"


@dataclass
class _Class:
    bases: list[str]
    columns: set[str]
    table: str | None


def _classes(tree: ast.Module) -> dict[str, _Class]:
    found: dict[str, _Class] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        columns: set[str] = set()
        table = None
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        if target.id == "__tablename__":
                            literal = _literal(statement.value)
                            table = literal if isinstance(literal, str) else None
                        elif (column := _column_name(statement.value, target.id)) is not None:
                            columns.add(column)
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
                attribute = statement.target.id
                if attribute.startswith("__"):
                    continue
                if statement.value is None:
                    if _is_mapped_annotation(statement.annotation):
                        columns.add(attribute)
                elif (column := _column_name(statement.value, attribute)) is not None:
                    columns.add(column)
        found[node.name] = _Class([_func_name(base) for base in node.bases], columns, table)
    return found


def _tables(tree: ast.Module) -> Iterator[tuple[str, set[str]]]:
    """``Table("name", metadata, Column("c", ...), ...)`` declarations."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _func_name(node.func) == "Table" and node.args):
            continue
        name = _literal(node.args[0])
        if not isinstance(name, str):
            continue
        columns = set()
        for arg in node.args[1:]:
            if isinstance(arg, ast.Call) and _func_name(arg.func) == "Column" and arg.args:
                column = _literal(arg.args[0])
                if isinstance(column, str):
                    columns.add(column)
        yield name, columns


def class_tables(trees: Iterable[ast.Module]) -> set[str]:
    """Tables an ORM class names with ``__tablename__``."""
    return {cls.table for tree in trees for cls in _classes(tree).values() if cls.table is not None}


def retired_tables(tree: ast.Module) -> set[str]:
    """The keys of a module-level ``RETIRED_TABLES`` dict literal."""
    node = module_assignments(tree).get(RETIRED_TABLES)
    if not isinstance(node, ast.Dict):
        return set()
    return {key for key in (_literal(k) for k in node.keys if k is not None) if isinstance(key, str)}


def orm_tables(trees: Iterable[ast.Module]) -> dict[str, set[str]]:
    """Mapped tables and their columns, mixin and base-class columns included (bases resolved by class name)."""
    classes: dict[str, _Class] = {}
    tables: dict[str, set[str]] = {}
    for tree in trees:
        classes.update(_classes(tree))
        for name, columns in _tables(tree):
            tables.setdefault(name, set()).update(columns)

    def inherited(name: str, seen: frozenset[str]) -> set[str]:
        cls = classes.get(name)
        if cls is None or name in seen:
            return set()
        columns = set(cls.columns)
        for base in cls.bases:
            columns |= inherited(base, seen | {name})
        return columns

    for name, cls in classes.items():
        if cls.table is not None:
            tables.setdefault(cls.table, set()).update(inherited(name, frozenset()))
    return tables


def contract_objects(tree: ast.Module) -> tuple[set[str], set[tuple[str, str]]]:
    """Active tables and columns registered outside the ORM."""
    tables: set[str] = set()
    columns: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _func_name(node.func)
        args = [_literal(arg) for arg in node.args]
        if name == "_migration_table" and args and isinstance(args[0], str):
            tables.add(args[0])
        elif name == "_migration_column" and len(args) >= 2:
            table, item = args[0], args[1]
            if isinstance(table, str) and isinstance(item, str):
                columns.add((table, item))
        elif name == "ExternallyOwnedObject" and len(args) >= 3 and all(isinstance(a, str) for a in args[:3]):
            if _literal(_arg(node, 3, "owner")) == "retired":
                continue
            kind, table, item = args[0], args[1], args[2]
            assert isinstance(table, str) and isinstance(item, str)
            if kind == "table":
                tables.add(table)
            elif kind == "column":
                columns.add((table, item))
    return tables, columns


class StableTagError(RuntimeError):
    """The latest stable release cannot be found or read; the rule fails instead of skipping."""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def _newest_stable(names: Iterable[str]) -> str | None:
    versions = []
    for name in names:
        match = STABLE_TAG.match(name.strip())
        if match:
            versions.append((tuple(int(part) for part in match.groups()), name.strip()))
    return max(versions)[1] if versions else None


def legacy_stables(root: Path) -> dict[str, str]:
    """Stable tag -> the ``main`` commit with its tree, for stable releases cut before the repository move."""
    path = root / LEDGER
    if not path.exists():
        return {}
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["releases"]
    except (ValueError, KeyError, TypeError) as error:
        raise StableTagError(f"cannot read {LEDGER}: {error}") from error
    stables = {}
    for entry in entries:
        tag, commit = entry.get("tag"), entry.get("main_commit")
        if not isinstance(tag, str) or not STABLE_TAG.match(tag):
            continue
        if commit is None:
            continue
        if not isinstance(commit, str) or not _SHA.fullmatch(commit):
            raise StableTagError(f"{LEDGER} gives {tag} main_commit {commit!r}, which is not a full commit SHA")
        stables[tag] = commit
    return stables


def latest_stable_tag(root: Path) -> str:
    """The newest ``vX.Y.Z`` tag, local or legacy; a clone without a local one (shallow CI) fetches it from origin."""
    try:
        local = _newest_stable(_git(root, "tag", "--list", "v*").splitlines())
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        raise StableTagError(f"cannot list git tags: {error}") from error
    legacy = legacy_stables(root)
    if local is None:
        try:
            remote = _git(root, "ls-remote", "--tags", "--refs", "origin", "v*")
            local = _newest_stable(line.rsplit("refs/tags/", 1)[-1] for line in remote.splitlines() if line)
            if local is not None:
                _git(root, "fetch", "--quiet", "--no-tags", "origin", f"+refs/tags/{local}:refs/tags/{local}")
        except (subprocess.CalledProcessError, FileNotFoundError) as error:
            detail = error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) else str(error)
            raise StableTagError(
                f"no stable vX.Y.Z tag locally and fetching it from origin failed: {detail}"
            ) from error
    newest = _newest_stable([*legacy, *([local] if local else [])])
    if newest is None:
        raise StableTagError(f"neither origin nor {LEDGER} has a vX.Y.Z release")
    return newest


def _readable_ref(root: Path, tag: str) -> str:
    """``tag`` when this clone has it; otherwise the ledger's ``main`` commit for it, fetched if this clone lacks it."""
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"], cwd=root).returncode == 0:
        return tag
    commit = legacy_stables(root).get(tag)
    if commit is None:
        return tag  # stable_schema reports the unreadable tag
    present = ["git", "cat-file", "-e", f"{commit}^{{commit}}"]
    if subprocess.run(present, cwd=root, capture_output=True).returncode != 0:
        try:
            _git(root, "fetch", "--quiet", "--no-tags", "origin", commit)
        except subprocess.CalledProcessError as error:
            raise StableTagError(f"cannot fetch {tag}'s main commit {commit}: {error.stderr.strip()}") from error
    return commit


@cache
def stable_schema(root: Path, tag: str) -> StableSchema:
    """Read ``tag``'s ORM models and schema contract with ``git show``; never imports the old code."""
    label, tag = tag, _readable_ref(root, tag)
    try:
        # No ``\b``: BSD regex (macOS git) does not support it and would skip ``sa.Table(`` files. The AST parse
        # below decides what is mapped.
        listed = _git(root, "grep", "-l", "-E", r"__tablename__|Table\(", tag, "--", "*.py")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:  # 1 means no match
            raise StableTagError(f"cannot read {tag}: {error.stderr.strip()}") from error
        listed = ""
    prefix = f"{tag}:"
    paths = sorted(
        path[len(prefix) :] if path.startswith(prefix) else path for path in listed.splitlines() if path.strip()
    )
    trees = []
    try:
        for path in paths:
            if PRODUCTION.matches(path) or path.startswith(
                ("framework/", "app/", "config/", "tools/", "agents/", "artifacts/")
            ):
                trees.append(ast.parse(_git(root, "show", f"{tag}:{path}"), filename=f"{tag}:{path}"))
        try:
            source = _git(root, "show", f"{tag}:{CONTRACT}")
        except subprocess.CalledProcessError:
            source = _git(root, "show", f"{tag}:migrations/schema_contract.py")
        contract = ast.parse(source, filename=f"{tag}:{CONTRACT}")
    except subprocess.CalledProcessError as error:
        raise StableTagError(f"cannot read {tag}: {error.stderr.strip()}") from error
    if not trees:
        raise StableTagError(f"{tag} has no ORM model files; refusing to treat every drop as safe")
    contract_tables, contract_columns = contract_objects(contract)
    retired: set[str] = set()
    try:
        managed = SQL_MANAGED if SQL_MANAGED in paths else "framework/database/sql_managed_schema.py"
        source = _git(root, "show", f"{tag}:{managed}")
    except subprocess.CalledProcessError:
        source = ""  # a release without the file retires nothing
    if source:
        retired = retired_tables(ast.parse(source, filename=f"{tag}:{SQL_MANAGED}")) - class_tables(trees)
    return StableSchema(label, orm_tables(trees), contract_tables, contract_columns, retired)


# -------------------------------------------------------------------------------------------- the findings


def drop_findings_for(
    path: str, tree: ast.Module, schema: StableSchema, *, release: str | None = None, when: str = WHEN
) -> Iterator[Finding]:
    release = release if release is not None else f"the latest stable release {schema.tag}"
    for drop in dropped_objects(tree):
        if drop.unresolved:
            yield Finding(
                DROP,
                path,
                drop.line,
                "drops a table or column whose name the rule cannot read statically; spell the name as a literal "
                "or loop over a module-level tuple of literals",
            )
            continue
        where = schema.maps(drop)
        if where is not None:
            yield Finding(
                DROP,
                path,
                drop.line,
                f"drops {drop.label}, which {release} still maps ({where}); drop it {when}",
            )


def reason_findings_for(path: str, tree: ast.Module) -> Iterator[Finding]:
    assignments = module_assignments(tree)
    flag = assignments.get("backward_compatible")
    if flag is None or _literal(flag) is not False:
        return
    reason_node = assignments.get("incompatible_reason")
    reason = _literal(reason_node)
    if not isinstance(reason, str) or not reason.strip():
        yield Finding(
            REASON,
            path,
            flag.lineno,
            "backward_compatible = False without a module-level incompatible_reason string",
        )
        return
    approval = _APPROVED.search(reason)
    explanation = _APPROVED.sub("", reason).strip(" .;:-")
    assert reason_node is not None
    if approval is None:
        yield Finding(REASON, path, reason_node.lineno, "incompatible_reason does not name who approved it")
    elif len(explanation) < _MIN_REASON:
        yield Finding(
            REASON,
            path,
            reason_node.lineno,
            "incompatible_reason does not explain why expand/contract is not possible",
        )


def new_revisions(repo: Repo) -> list[str]:
    """Revision files this branch adds (merged history is exempt)."""
    changes = repo.branch_files()
    # MIG-2 still checks every byte when the locked lineage moves under the package.
    return sorted(
        path
        for path in changes.new
        if SCOPE.matches(path)
        and (repo.root / path).is_file()
        and path.removeprefix("agentflow_core/") not in changes.other
    )


class CompatibleAfterError(ValueError):
    """``compatible_after`` does not name a merged ancestor revision the rule can read."""


@dataclass(frozen=True)
class _RevisionFile:
    path: str
    down: tuple[str, ...]


def _revision_files(root: Path) -> dict[str, _RevisionFile]:
    """Every revision under ``agentflow_core/migrations/versions`` in the working tree, by id, with its parents."""
    found: dict[str, _RevisionFile] = {}
    for file in sorted((root / VERSIONS).glob("*.py")):
        assignments = module_assignments(ast.parse(file.read_text(encoding="utf-8"), filename=str(file)))
        revision = _literal(assignments.get("revision"))
        down = _literal(assignments.get("down_revision"))
        if not isinstance(revision, str):
            continue
        if isinstance(down, str):
            parents: tuple[str, ...] = (down,)
        elif isinstance(down, tuple | list):
            parents = tuple(parent for parent in down if isinstance(parent, str))
        else:
            parents = ()
        found[revision] = _RevisionFile(file.relative_to(root).as_posix(), parents)
    return found


def _is_ancestor(revisions: dict[str, _RevisionFile], start: str, wanted: str) -> bool:
    pending, seen = [start], set()
    while pending:
        current = pending.pop()
        if current in seen or current not in revisions:
            continue
        seen.add(current)
        for parent in revisions[current].down:
            if parent == wanted:
                return True
            pending.append(parent)
    return False


def compatible_after_commit(repo: Repo, tree: ast.Module, declared: ast.expr, new: set[str]) -> tuple[str, str]:
    """``(revision, commit)``: the merged ancestor ``compatible_after`` names and the commit that added its file."""
    after = _literal(declared)
    if not isinstance(after, str) or not after.strip():
        raise CompatibleAfterError(f"{COMPATIBLE_AFTER} must be a revision id written as a string literal")
    own = _literal(module_assignments(tree).get("revision"))
    revisions = _revision_files(repo.root)
    if after not in revisions:
        raise CompatibleAfterError(f"{COMPATIBLE_AFTER} = {after!r} is not a revision under {VERSIONS}")
    if revisions[after].path in new:
        raise CompatibleAfterError(
            f"{COMPATIBLE_AFTER} = {after!r} is added by this branch; name a revision already merged after the "
            "change that stopped mapping the dropped objects"
        )
    if not isinstance(own, str) or not _is_ancestor(revisions, own, after):
        raise CompatibleAfterError(f"{COMPATIBLE_AFTER} = {after!r} is not an ancestor of this revision")
    try:
        commit = _git(repo.root, "log", "-n", "1", "--diff-filter=A", "--format=%H", "--", revisions[after].path)
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        raise CompatibleAfterError(f"cannot find the commit that added {revisions[after].path}: {error}") from error
    if not commit.strip():
        raise CompatibleAfterError(f"cannot find the commit that added {revisions[after].path}")
    return after, commit.strip()


def drop_findings(repo: Repo) -> Iterator[Finding]:
    revisions = [(path, repo.source(path).tree) for path in new_revisions(repo)]
    revisions = [(path, tree) for path, tree in revisions if dropped_objects(tree)]
    if not revisions:
        return
    new = set(new_revisions(repo))
    stable: StableSchema | StableTagError | None = None
    for path, tree in revisions:
        declared = module_assignments(tree).get(COMPATIBLE_AFTER)
        if declared is not None:
            try:
                after, commit = compatible_after_commit(repo, tree, declared, new)
                schema = stable_schema(repo.root, commit)
            except (CompatibleAfterError, StableTagError) as error:
                yield Finding(DROP, path, declared.lineno, str(error))
                continue
            yield from drop_findings_for(
                path,
                tree,
                schema,
                release=f"{COMPATIBLE_AFTER} revision {after} (commit {commit[:12]})",
                when=f"after a revision merged once nothing maps it, and name that one in {COMPATIBLE_AFTER}",
            )
            continue
        if stable is None:
            try:
                stable = stable_schema(repo.root, latest_stable_tag(repo.root))
            except StableTagError as error:
                stable = error
        if isinstance(stable, StableTagError):
            yield Finding(
                DROP, path, dropped_objects(tree)[0].line, f"cannot check against the stable release: {stable}"
            )
            continue
        yield from drop_findings_for(path, tree, stable)


def reason_findings(repo: Repo) -> Iterator[Finding]:
    for path in new_revisions(repo):
        yield from reason_findings_for(path, repo.source(path).tree)


_NEW_ONLY = "Merged revisions are exempt. Their bytes are locked in agentflow_core/migrations/versions.lock."

RULES = [
    Rule(
        id=DROP,
        title="revision drops a table or column the latest stable release still maps",
        detector=Script(drop_findings),
        scope=SCOPE,
        waivers="none",
        fix=(
            "Ship the drop as expand/contract: (1) stop mapping, reading and writing the column or table, and merge "
            "that; (2) drop it in a revision that declares backward_compatible = True and "
            'compatible_after = "<a revision merged after step 1>". Each database then runs the drop rolling once '
            "it has applied that revision, and in strict maintenance before. See migrations/README.md, 'How to drop "
            "a column'."
        ),
        example="agentflow_core/migrations/README.md",
        rationale=(
            "The previous release serves during a deploy, and self-hosters upgrade from the latest stable release: "
            "a drop of anything it maps breaks it mid-deploy. #3276 (0480) dropped six columns v0.8.0 still mapped, "
            "seven hours after they fell out of use; one release later the same drop would have been compatible. "
            "Without compatible_after the latest stable tag is the reference; with it, the commit that added the named "
            "revision is, and the deploy-time plan keeps the safety per database. No case to waive. " + _NEW_ONLY
        ),
    ),
    Rule(
        id=REASON,
        title="backward_compatible = False without an approved incompatible_reason",
        detector=Script(reason_findings),
        scope=SCOPE,
        waivers="none",
        fix=(
            'Make the revision compatible (expand/contract), or declare `incompatible_reason = "<why expand/contract '
            'is not possible here>; approved by <name>"` next to `backward_compatible = False`.'
        ),
        example="agentflow_core/migrations/README.md",
        rationale=(
            "An incompatible revision forces maintenance downtime on every deploy that carries it, and most were "
            "drops that one more release would have made compatible. Saying why, and who agreed, makes it a decision "
            "rather than a default. " + _NEW_ONLY
        ),
    ),
]
