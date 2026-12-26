"""Pick the tests a change affects from the recorded test map (``test_map.py``).

- The code of a function changed: the tests that entered it.
- Something else with a name changed (a constant, a class, an import, a signature): the tests that entered code which
  uses that name, followed through real imports and through other load-time code.
- A class attribute changed: the tests that use the class and entered code naming the attribute.
- A method appeared or went: the tests that name it, and for an override the tests that use the class.
- A file that tests read changed: those tests. A new file: the tests that read others in its directory.
- A migration changed: the tests that entered code using the tables it names.

Code that more than a quarter of all tests enter, such as logging, cannot tell tests apart. A change there selects
the tests that name it; ``--all`` runs the rest.

A session fixture of a ``conftest.py`` is entered by one test only, so a change there selects the tests that ask for it,
also through other fixtures. A new file that only defines names matters where changed code uses them, which the rules
above follow. Where a file may do more than that, such as register a tool or hold an ``autouse`` session fixture,
``scripts/changed_tests.py`` adds every test that imports it.

A test that was added or changed after the recording always runs. Its imports do not show that an edit cannot reach it:
it may read source files, where even a comment can matter, or get code through a fixture.

Known limits: a recorded test that reaches other code since the recording, because product code changed, is picked by
what it entered then. What a change does only through the database is invisible: an agent's definition, for example,
reaches many tests as a row of the synced catalog.
"""

from __future__ import annotations

import ast
import contextlib
from dataclasses import dataclass, field
from functools import cache
import json
from pathlib import Path
import re
import sqlite3

from scripts.changed_tests import related_tests, subprocess_tests, with_parents
from scripts.local_tests.code_facts import Code, File, module_name, read_path
from scripts.local_tests.recorder import READ
from scripts.local_tests.test_map import ROOT, VERSION, blobs, code_of_tests, function_of, sync, unpack

SHARED = 0.25
# Past either limit the map describes another program, and tests are picked by imports instead.
OLDEST_DAYS = 7
SMALLEST_MATCH = 0.5
# Their result outlives the test that made it, so later tests use it without entering the function.
_REMEMBERED = {"cache", "lru_cache", "cached", "cached_property"}
_LASTING_SCOPES = {"session", "package", "module", "class"}
_Function = ast.FunctionDef | ast.AsyncFunctionDef
# What a new file can hold and still do nothing until other code uses its names.
_PLAIN_DECORATORS = _REMEMBERED | {
    *("dataclass", "total_ordering", "final", "runtime_checkable", "overload", "override", "deprecated"),
    *("property", "setter", "staticmethod", "classmethod", "abstractmethod", "wraps"),
    *("contextmanager", "asynccontextmanager", "field_validator", "model_validator", "field_serializer"),
}
_PLAIN_CLASS_KEYWORDS = {"frozen", "total", "extra", "strict", "arbitrary_types_allowed", "from_attributes"}
_PLAIN_CALLS = {
    *("dict", "frozenset", "list", "set", "tuple", "str", "int", "float", "Path", "Decimal", "timedelta", "compile"),
    *("TypeVar", "ParamSpec", "NewType", "ContextVar", "Lock", "cast", "get_logger", "getLogger"),
    *("Field", "field", "ConfigDict", "StringConstraints", "TypeAdapter"),
}
_PLAIN_BASES = {
    *("object", "ABC", "Protocol", "Generic", "NamedTuple", "TypedDict", "BaseModel", "Exception", "BaseException"),
    *("Enum", "StrEnum", "IntEnum", "Flag", "IntFlag", "str", "int", "dict", "list", "tuple"),
}


@dataclass
class Selection:
    # Why, and the tests it adds, as a bit set. Each test counts under the first reason that selects it.
    reasons: list[tuple[str, int]] = field(default_factory=list)
    # The same reasons with all of their tests.
    affected: dict[str, int] = field(default_factory=dict)
    tests: int = 0
    # Functions that too many tests enter to tell them apart.
    shared: set[str] = field(default_factory=set)
    # Changed files whose effect the map cannot know.
    unknown: set[str] = field(default_factory=set)
    # Files that use a changed name in load-time code that defines nothing, such as ``app.add_middleware(name)``.
    wired: set[str] = field(default_factory=set)

    def add(self, tests: int, reason: str) -> None:
        if tests:
            self.affected[reason] = self.affected.get(reason, 0) | tests
        if new := tests & ~self.tests:
            self.tests |= new
            self.reasons.append((reason, new))


def _is_test_module(path: str) -> bool:
    return path.startswith("tests/") and path.rpartition("/")[2].startswith("test_")


def _last_name(node: ast.expr) -> str:
    """``b`` for ``a.b``, ``a.b(1)`` and ``a.b[int]``."""
    match node:
        case ast.Call(func=inner) | ast.Subscript(value=inner):
            return _last_name(inner)
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name
    return ""


def _fixture_options(function: _Function) -> dict[str | None, ast.expr]:
    return {
        option.arg: option.value
        for decorator in function.decorator_list
        if isinstance(decorator, ast.Call) and _last_name(decorator) == "fixture"
        for option in decorator.keywords
    }


def _is_lasting(function: _Function) -> bool:
    match _fixture_options(function).get("scope", ast.Constant("function")):
        case ast.Constant(value="function"):
            return False
    return True


def _is_asked_for_by_name(function: _Function) -> bool:
    return _fixture_options(function).keys() <= {"scope", "params", "ids", "loop_scope"}


def _calls_only(allowed: set[str], *nodes: ast.AST | None) -> bool:
    return all(
        _last_name(child) in allowed
        for node in nodes
        if node
        for child in ast.walk(node)
        if isinstance(child, ast.Call)
    )


def _only_defines(node: ast.stmt, used: frozenset[str]) -> bool:
    """Whether a load-time statement only binds names. Anything not known to be harmless may change other code.

    ``used``: the names that the file uses. An import of any other name is there for what the module does when loaded.
    """
    match node:
        case ast.FunctionDef(decorator_list=decorators) | ast.AsyncFunctionDef(decorator_list=decorators):
            return (
                all(_last_name(decorator) in _PLAIN_DECORATORS for decorator in decorators)
                and _calls_only(_PLAIN_DECORATORS | _PLAIN_CALLS, *decorators)
                and _calls_only(_PLAIN_CALLS, node.args, node.returns)
            )
        case ast.ClassDef(bases=bases, keywords=keywords, decorator_list=decorators, body=body):
            return (
                all(_last_name(decorator) in _PLAIN_DECORATORS for decorator in decorators)
                and _calls_only(_PLAIN_DECORATORS | _PLAIN_CALLS, *decorators)
                and all(_last_name(base) in _PLAIN_BASES or _last_name(base).endswith("Error") for base in bases)
                and all(keyword.arg in _PLAIN_CLASS_KEYWORDS for keyword in keywords)
                and _calls_only(_PLAIN_CALLS, *bases, *keywords)
                and all(_only_defines(child, used) for child in body)
            )
        case ast.If(test=test, body=body, orelse=orelse):
            runs = orelse if _last_name(test) == "TYPE_CHECKING" else [*body, *orelse]
            return _calls_only(_PLAIN_CALLS, test) and all(_only_defines(child, used) for child in runs)
        case ast.Assign(targets=targets):
            parts = [
                part for target in targets for part in (target.elts if isinstance(target, ast.Tuple) else [target])
            ]
            return all(isinstance(part, ast.Name) for part in parts) and _calls_only(_PLAIN_CALLS, node)
        case ast.AnnAssign(target=target):
            return isinstance(target, ast.Name) and _calls_only(_PLAIN_CALLS, node)
        case ast.ImportFrom(module="__future__"):
            return True
        case ast.Import(names=names) | ast.ImportFrom(names=names):
            return all((alias.asname or alias.name.partition(".")[0]) in used for alias in names)
        case ast.Expr(value=ast.Constant()):
            return True
    return isinstance(node, ast.Pass)


class Selector:
    """``change`` maps each changed path to its text before and after, or ``None`` where it does not exist."""

    def __init__(
        self, database: sqlite3.Connection, change: dict[str, tuple[str | None, str | None]], root: Path
    ) -> None:
        self.database = database
        self.root = root
        self.change = change
        self.selection = Selection()
        self.limit = SHARED * database.execute("SELECT count(*) FROM test").fetchone()[0]
        self.modules: dict[str, int] = {}
        for index, module in database.execute("SELECT id, module FROM test"):
            self.modules[module] = self.modules.get(module, 0) | 1 << index
        self.files = {
            path: (identity, module) for identity, path, module in database.execute("SELECT id, path, module FROM file")
        }
        self.class_users = cache(self._class_users)
        self.entered = cache(self._entered)

    # What the map says

    def _entered(self, path: str, name: str) -> tuple[int, bool]:
        """The tests that entered a function, and whether they are too many to mean anything."""
        row = self.database.execute("SELECT count, tests FROM entered WHERE path = ? AND name = ?", (path, name))
        count, tests = row.fetchone() or (0, None)
        return (unpack(tests) if tests else 0), count > self.limit

    def _entered_any(self, path: str, prefix: str = "") -> int:
        """The tests that entered any function of a file, or of one class in it."""
        rows = self.database.execute(
            "SELECT tests FROM entered WHERE path = ? AND name GLOB ? AND name NOT IN (?, '<module>') AND count <= ?",
            (path, f"{prefix}*", READ, self.limit),
        )
        tests = 0
        for (packed,) in rows:
            tests |= unpack(packed)
        return tests

    def _naming(self, name: str) -> list[tuple[str, str, bool]]:
        """Every path, owner and kind of code that uses ``name``."""
        return self.database.execute(
            "SELECT file.path, code.owner, code.is_function FROM uses CROSS JOIN code ON code.id = uses.code "
            "CROSS JOIN file ON file.id = code.file WHERE uses.name = (SELECT id FROM name WHERE name = ?)",
            (name,),
        ).fetchall()

    def _importers(self, module: str, name: str) -> set[tuple[str, str]]:
        """Paths that import ``name`` from ``module`` ("" for the module itself), and what they call it."""
        found = set(
            self.database.execute(
                "SELECT file.path, bound FROM import JOIN file ON file.id = file WHERE base = ? AND name = ?",
                (module, name),
            )
        )
        if not name and "." in module:  # from package import module
            package, _, last = module.rpartition(".")
            found |= self._importers(package, last)
        return found

    def _bases(self, path: str, owner: str) -> set[str]:
        rows = self.database.execute(
            "SELECT bases FROM code JOIN file ON file.id = code.file WHERE path = ? AND owner = ? AND declares_class",
            (path, owner),
        )
        return {name for (bases,) in rows for name in json.loads(bases)}

    # Following names

    def _follow(self, start: list[tuple[str, str]], selection: Selection) -> None:
        """Select the tests that use any of the module-level names in ``start``, as (path, name)."""
        pending, done = list(start), set()
        while pending:
            path, name = pending.pop()
            if (path, name) in done:
                continue
            done.add((path, name))
            module = self.files[path][1] if path in self.files else path.removesuffix(".py").replace("/", ".")
            users = {(path, name)}
            for importer, bound in self._importers(module, name):
                users.add((importer, bound))
                if importer not in self.modules:
                    pending.append((importer, bound))
            users |= {(importer, name) for importer, _ in self._importers(module, "")}
            pending.extend((importer, name) for importer, _ in self._importers(module, "*"))
            for user, bound in users:
                pending.extend(self._use(user, bound, f"{path}:{name}", selection))

    def _use(self, path: str, name: str, source: str, selection: Selection) -> list[tuple[str, str]]:
        """Select the tests that enter code of ``path`` using ``name``; return the module-level names built from it."""
        if path not in self.files:
            return []
        rows = self.database.execute(
            "SELECT owner, is_function, binds FROM code CROSS JOIN uses ON uses.code = code.id "
            "WHERE code.file = ? AND uses.name = (SELECT id FROM name WHERE name = ?)",
            (self.files[path][0], name),
        ).fetchall()
        built = []
        functions = (
            {
                owner
                for (owner,) in self.database.execute(
                    "SELECT owner FROM code WHERE file = ? AND is_function", (self.files[path][0],)
                )
            }
            if any(owner and not is_function for owner, is_function, _ in rows)
            else set()
        )
        for owner, is_function, binds in rows:
            names = json.loads(binds)
            if not is_function and names == [name]:
                continue
            if is_function or owner in functions:
                tests, shared = self.entered(path, owner)
                if shared:
                    selection.shared.add(f"{path}:{owner}")
                else:
                    selection.add(tests, f"enter {path}:{owner}, which uses {source}")
            elif path in self.modules:
                selection.add(self.modules[path], f"use {source}")
            elif owner:
                selection.add(self._entered_any(path, f"{owner}."), f"use {path}:{owner}, which uses {source}")
            elif names:
                built += [(path, bound) for bound in names]
            else:
                selection.wired.add(path)
        return built

    def _class_users(self, path: str, owner: str) -> int:
        selection = Selection()
        self._follow([(path, owner.partition(".")[0])], selection)
        return selection.tests | self._entered_any(path, f"{owner}.")

    # What changed

    def select(self) -> Selection:
        add = self.selection.add
        for path, (before, after) in self.change.items():
            add(self.modules.get(path, 0), "are in a changed test module")
            add(self.entered(path, READ)[0], f"read {path}")
            if before is None:
                directory = path.rpartition("/")[0]
                rows = self.database.execute("SELECT path, tests FROM entered WHERE name = ?", (READ,))
                for other, tests in rows:
                    if other.rpartition("/")[0] == directory:
                        add(unpack(tests), f"read files beside {path}")
            if not path.endswith(".py") or _is_test_module(path):
                continue
            if path.startswith("agentflow_core/migrations/versions/"):
                self._migration(path, before, after)
            try:
                old, new = (read_path(path, text or "") for text in (before, after))
            except SyntaxError:
                self.selection.unknown.add(path)
                continue
            if self._is_newer_than_the_map(path, old, new):
                self.selection.unknown.add(path)
            if before is None and not (
                self._only_defines_names(path, after or "") and self._users_are_known(path, new)
            ):
                self.selection.unknown.add(path)
            self._source(path, old, new)
        return self.selection

    def _is_newer_than_the_map(self, path: str, old: File, new: File) -> bool:
        """Whether a function changed that the recorded commit did not have, so no test could have entered it."""
        row = self.database.execute("SELECT functions FROM recorded WHERE path = ?", (path,)).fetchone()
        recorded = set(json.loads(row[0])) if row else set()
        return any(
            name not in recorded and (name not in new.functions or new.functions[name].digest != code.digest)
            for name, code in old.functions.items()
        )

    def _only_defines_names(self, path: str, source: str) -> bool:
        """Whether a new file has an effect only where changed code uses a name from it, which is followed anyway.

        Not so when loading it registers something, or when a file that did not change imports it.
        """
        importers = {
            user
            for (user,) in self.database.execute(
                "SELECT DISTINCT file.path FROM import JOIN file ON file.id = file "
                "WHERE base = ?1 OR base || '.' || name = ?1",
                (module_name(path),),
            )
        }
        tree = ast.parse(source)
        used = frozenset(node.id for node in ast.walk(tree) if isinstance(node, ast.Name))
        return importers <= self.change.keys() and all(_only_defines(node, used) for node in tree.body)

    def _users_are_known(self, path: str, file: File) -> bool:
        """Whether the map can tell which tests reach the code that uses a new file."""
        names = {code.owner.partition(".")[0] for code in file.code if code.owner}
        names |= {name for code in file.statements if not code.owner for name in code.binds}
        users = Selection()
        self._follow([(path, name) for name in names], users)
        return not users.shared and not users.wired

    def _migration(self, path: str, before: str | None, after: str | None) -> None:
        strings = " ".join(
            node.value
            for text in (before, after)
            if text
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
        follow = []
        for word in sorted(set(re.findall(r"[a-z_][a-z0-9_]*", strings))):
            models = self.database.execute(
                "SELECT file.path, owner FROM model JOIN file ON file.id = file WHERE name = ?", (word,)
            ).fetchall()
            follow += models
            if models:
                for user, owner in self.database.execute(
                    "SELECT file.path, owner FROM word JOIN file ON file.id = file WHERE word = ?", (word,)
                ).fetchall():
                    tests, shared = self.entered(user, owner)
                    tests = self.modules.get(user, 0 if shared else tests)
                    self.selection.add(tests, f"name the table {word}, which {path} changes")
        self._follow(follow, self.selection)

    def _source(self, path: str, old: File, new: File) -> None:
        add, follow = self.selection.add, []
        kept_classes = {code.owner for code in old.statements if code.declares_class} & {
            code.owner for code in new.statements if code.declares_class
        }
        for name in old.functions.keys() | new.functions.keys():
            before, after = old.functions.get(name), new.functions.get(name)
            if before and after and before.digest == after.digest:
                continue
            self._function(path, name)
            owner, _, last = name.rpartition(".")
            if not before or not after:
                if not owner:
                    follow.append((path, last))
                elif owner in kept_classes:
                    self._method(path, owner, last)
        digests = [{(code.owner, code.digest) for code in file.statements} for file in (old, new)]
        functions = old.functions.keys() | new.functions.keys()
        for code in (*old.statements, *new.statements):
            key = (code.owner, code.digest)
            if key in digests[0] and key in digests[1]:
                if code.owner in functions and self._changed(code.owner, old, new):
                    self._remembered(path, code, follow)
            elif not code.owner:
                follow += [(path, name) for name in code.binds]
                if not code.binds:
                    add(self._entered_any(path), f"enter {path}, whose load-time code changed")
            elif code.owner in functions:  # a signature or a decorator
                self._function(path, code.owner)
                self._remembered(path, code, follow)
                if "." not in code.owner:
                    follow.append((path, code.owner))
            elif code.declares_class:
                follow.append((path, code.owner.partition(".")[0]))
            elif code.owner in kept_classes:
                for name in code.binds:
                    self._attribute(path, code.owner, name)
                if not code.binds:
                    add(self._entered_any(path, f"{code.owner}."), f"use {path}:{code.owner}")
        self._follow(follow, self.selection)

    @staticmethod
    def _changed(name: str, old: File, new: File) -> bool:
        before, after = old.functions.get(name), new.functions.get(name)
        return not before or not after or before.digest != after.digest

    def _remembered(self, path: str, declaration: Code, follow: list[tuple[str, str]]) -> None:
        """Only the first test to use a cached result or a session fixture entered the function that made it."""
        if path.startswith("tests/"):
            lasting = "fixture" in declaration.uses and declaration.uses & _LASTING_SCOPES
            if lasting and not self._fixture_users(path, declaration.owner):
                self.selection.unknown.add(path)
        elif declaration.uses & _REMEMBERED:
            follow.append((path, declaration.owner.partition(".")[0]))

    def _fixture_users(self, path: str, name: str) -> bool:
        """Select the tests that ask for a lasting fixture of a conftest. False where the map cannot tell them."""
        pending, done = [(path, name)], set()
        while pending:
            path, name = pending.pop()
            if (path, name) in done:
                continue
            done.add((path, name))
            directory, _, file = path.rpartition("/")
            if file != "conftest.py" or self._importers(module_name(path), name):
                return False
            if not all(map(_is_asked_for_by_name, self._definitions(path, name))):
                return False
            for user, owner, _ in self._naming(name):
                if not user.startswith(f"{directory}/") or (user, owner) == (path, name):
                    continue
                definitions = self._definitions(user, owner)
                if user in self.modules and not (definitions and not any(map(_is_lasting, definitions))):
                    self.selection.add(self.modules[user], f"use {path}:{name}")
                elif not definitions:
                    return False
                elif any(map(_is_lasting, definitions)):
                    pending.append((user, owner))
                else:
                    self.selection.add(self.entered(user, owner)[0], f"enter {user}:{owner}, which uses {name}")
        return True

    def _definitions(self, path: str, name: str) -> list[_Function]:
        """Every version of a function, of a changed file before and after."""
        texts = self.change[path] if path in self.change else ((self.root / path).read_text(encoding="utf-8"),)
        found = []
        for text in filter(None, texts):
            nodes: list[ast.AST] = [ast.parse(text)]
            for part in name.split("."):
                nodes = [
                    child
                    for node in nodes
                    for child in ast.iter_child_nodes(node)
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child.name == part
                ]
            found += [node for node in nodes if not isinstance(node, ast.ClassDef)]
        return found  # type: ignore[return-value]

    def _function(self, path: str, name: str) -> None:
        tests, shared = self.entered(path, name)
        if not shared:
            self.selection.add(tests, f"enter {path}:{name}")
            return
        self.selection.shared.add(f"{path}:{name}")
        last = name.rpartition(".")[2]
        for user, _, _ in self._naming(last):
            self.selection.add(self.modules.get(user, 0), f"name {last}")

    def _method(self, path: str, owner: str, name: str) -> None:
        """It appeared or went. Whoever called it entered it; left are the tests that patch it, and overrides."""
        known_as = owner.partition(".")[0]
        near = {user for user, _ in self._importers(self.files[path][1], "")} if path in self.files else set()
        near |= {
            user
            for (user,) in self.database.execute(
                "SELECT DISTINCT file.path FROM import JOIN file ON file.id = file WHERE name = ?", (known_as,)
            )
        }
        for user, _, _ in self._naming(name):
            if user in near:
                self.selection.add(self.modules.get(user, 0), f"name {owner}.{name}")
        if name.startswith("__") or self._overrides(path, owner, name):
            self.selection.add(self._entered_any(path, f"{owner}."), f"use {path}:{owner}, whose {name} changed")

    def _overrides(self, path: str, owner: str, name: str) -> bool:
        """Whether a class that this one names as a base, or that names this one, has the method too."""
        bases, last = self._bases(path, owner), owner.rpartition(".")[2]
        others = self.database.execute(
            "SELECT file.path, owner FROM code JOIN file ON file.id = code.file WHERE last = ? AND is_function", (name,)
        ).fetchall()
        classes = {(other, method.rpartition(".")[0]) for other, method in others} - {(path, owner), (path, "")}
        return any(
            other.rpartition(".")[2] in bases or last in self._bases(other_path, other)
            for other_path, other in classes
            if other
        )

    def _attribute(self, path: str, owner: str, name: str) -> None:
        if name.startswith("__"):
            self.selection.add(self._entered_any(path, f"{owner}."), f"use {path}:{owner}, whose {name} changed")
            return
        using = self.class_users(path, owner)
        for user, code, _ in self._naming(name):
            tests = self.entered(user, code)[0] if code else self.modules.get(user, 0)
            self.selection.add(tests & using, f"enter {user}:{code}, which names {owner}.{name}")


class Unusable(Exception):
    """The map cannot say anything about this checkout."""


@dataclass
class Choice:
    """What to run: ``modules``, without the tests in ``deselect``."""

    modules: list[str]
    deselect: set[str]
    count: int
    explanation: list[str]
    # The recorded tests among them, and those behind each reason.
    tests: list[str]
    reasons: list[list[str]]


def _check(database: sqlite3.Connection, now: float, root: Path) -> str:
    """Describe the map, or raise ``Unusable``."""
    recorded_tests = database.execute("SELECT 1 FROM sqlite_master WHERE name = 'recorded_test'").fetchone()
    if database.execute("PRAGMA user_version").fetchone()[0] != VERSION or not recorded_tests:
        raise Unusable("it was made for another version of this command")
    commit, recorded = database.execute("SELECT commit_id, recorded FROM about").fetchone()
    hours = max(0, (now - recorded) / 3600)
    age = f"{hours:.0f} hours" if hours < 48 else f"{hours / 24:.0f} days"
    if hours > OLDEST_DAYS * 24:
        raise Unusable(f"it is {age} old")
    known = dict(database.execute("SELECT path, blob FROM recorded"))
    same = sum(known.get(path) == blob for path, blob in blobs(root).items() if path.endswith(".py"))
    if same < SMALLEST_MATCH * len(known):
        raise Unusable(f"only {same} of its {len(known)} source files are the same in this checkout")
    return f"Test map: commit {commit[:9]} of main, recorded {age} ago."


def choose(path: Path, change: dict[str, tuple[str | None, str | None]], now: float, root: Path = ROOT) -> Choice:
    with contextlib.closing(sqlite3.connect(path)) as database:
        about = _check(database, now, root)
        sync(database, root)
        selection = Selector(database, change, root).select()
        names: dict[str, dict[str, bool]] = {}
        recorded_names = []
        for index, name, module in database.execute("SELECT id, name, module FROM test"):
            recorded_names.append((index, name))
            names.setdefault(module, {})[name] = bool(selection.tests >> index & 1)
        imports: dict[str, set[str]] = {}
        for module, base, name in database.execute(
            "SELECT module, base, name FROM file LEFT JOIN import ON import.file = file.id"
        ):
            targets = imports.setdefault(module, set())
            if base:
                targets.update((base, f"{base}.{name}") if name else (base,))
        imports = {module: with_parents(targets) for module, targets in imports.items()}
        then = {(file, owner): code for file, owner, code in database.execute("SELECT * FROM recorded_test")}
        present = code_of_tests(database)
        unrecorded = {test for test, code in present.items() if then.get(test) != code}
        both = then.keys() & present.keys()
        if len(both & unrecorded) > (1 - SMALLEST_MATCH) * len(both):
            raise Unusable(f"{len(both & unrecorded)} of its {len(both)} tests look changed in this checkout")
    whole = {file for file in change if _is_test_module(file) and (root / file).exists()}
    whole |= subprocess_tests(change, root)
    by_import = (
        set(related_tests(sorted(selection.unknown), root, imports=imports)) - whole if selection.unknown else set()
    )
    whole |= by_import
    with_new = {file for file, _ in unrecorded if _is_test_module(file)} - whole if change else set()
    entered = {module for module, tests in names.items() if any(tests.values()) and (root / module).exists()}
    modules = sorted(whole | entered | with_new)
    deselect = {
        name
        for module in modules
        if module not in whole
        for name, picked in names.get(module, {}).items()
        if not picked and function_of(name) not in unrecorded
    }
    count = sum(
        len(names.get(module, {})) if module in whole else sum(names.get(module, {}).values()) for module in modules
    )
    lines = [
        about,
        f"Files changed: {len(change)}. Selected from the map: {count} of {sum(map(len, names.values()))} tests.",
    ]
    reasons = sorted(((tests.bit_count(), why) for why, tests in selection.reasons), reverse=True)
    lines += [f"  {number} {why}" for number, why in reasons[:10]]
    if len(reasons) > 10:
        lines.append(f"  {sum(number for number, _ in reasons[10:])} for {len(reasons) - 10} other reasons")
    if by_import:
        lines.append(
            f"  all tests of {len(by_import)} modules that import what the map cannot know: "
            + _some(sorted(selection.unknown))
        )
    if with_new:
        lines.append(
            f"  and {sum(file in with_new for file, _ in unrecorded)} test functions the map cannot judge, in "
            f"{len(with_new)} modules: added or changed since it was recorded, or failed then"
        )
    if selection.shared:
        lines.append(f"Too many tests use this to pick by it: {_some(sorted(selection.shared))}")
    tests = [name for module in modules for name in names.get(module, {}) if name not in deselect]
    by_index = {index: name for index, name in recorded_names if selection.tests >> index & 1}
    affected = [
        [name for index, name in by_index.items() if tests >> index & 1] for tests in selection.affected.values()
    ]
    return Choice(modules, deselect, count, lines, tests, affected)


def _some(items: list[str]) -> str:
    return ", ".join(items[:3]) + (f" and {len(items) - 3} more" if len(items) > 3 else "")
