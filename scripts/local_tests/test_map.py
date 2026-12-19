"""The test map: which tests enter each function and read each file, and what every source file defines and names.

``python -m scripts.local_tests.test_map OUTPUT RECORDINGS`` builds it from what ``recorder.py`` recorded.
``selection.py`` reads it. One SQLite file holds both halves, so a run on a laptop opens it without loading it, and
replaces only the rows of files that differ from the recorded commit.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import zlib

from scripts.local_tests.code_facts import File, module_name, read_path
from scripts.local_tests.recorder import LOAD, READ

ROOT = Path(__file__).resolve().parents[2]
VERSION = 1
# About 25 tests fail only because the recording runs on Python 3.12. Many more mean that a service was down.
MOST_FAILURES = 50
SCHEMA = """
CREATE TABLE about (commit_id TEXT, recorded REAL);
CREATE TABLE test (id INTEGER PRIMARY KEY, name TEXT NOT NULL, module TEXT NOT NULL);
CREATE TABLE entered (path TEXT, name TEXT, count INTEGER, tests BLOB, PRIMARY KEY (path, name)) WITHOUT ROWID;
CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT UNIQUE, module TEXT, blob TEXT);
CREATE TABLE code (
    id INTEGER PRIMARY KEY, file INTEGER, owner TEXT, last TEXT, is_function INTEGER, declares_class INTEGER,
    binds TEXT, bases TEXT, digest TEXT
);
CREATE TABLE name (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE uses (name INTEGER, code INTEGER, PRIMARY KEY (name, code)) WITHOUT ROWID;
CREATE TABLE import (base TEXT, name TEXT, file INTEGER, bound TEXT, PRIMARY KEY (base, name, file, bound))
    WITHOUT ROWID;
CREATE TABLE word (word TEXT, file INTEGER, owner TEXT, PRIMARY KEY (word, file, owner)) WITHOUT ROWID;
CREATE TABLE recorded (path TEXT PRIMARY KEY, blob TEXT, functions TEXT) WITHOUT ROWID;
CREATE TABLE recorded_test (path TEXT, owner TEXT, code TEXT, PRIMARY KEY (path, owner)) WITHOUT ROWID;
CREATE TABLE model (name TEXT, file INTEGER, owner TEXT, PRIMARY KEY (name, file, owner)) WITHOUT ROWID;
CREATE INDEX code_file ON code (file);
CREATE INDEX code_last ON code (last) WHERE is_function;
CREATE INDEX import_file ON import (file);
CREATE INDEX word_file ON word (file);
"""


def pack(tests: Iterable[int]) -> bytes:
    mask = 0
    for test in tests:
        mask |= 1 << test
    return zlib.compress(mask.to_bytes((mask.bit_length() + 7) // 8, "little"))


def unpack(tests: bytes) -> int:
    """A set of tests as an integer with bit N set for test N."""
    return int.from_bytes(zlib.decompress(tests), "little")


def blobs(root: Path = ROOT) -> dict[str, str]:
    """The git object id of every tracked file. The local containers' index follows the working tree."""
    listed = subprocess.check_output(["git", "ls-files", "-s", "-z"], cwd=root, text=True)
    rows = (line.partition("\t") for line in listed.split("\0") if line)
    return {path: status.split()[1] for status, _, path in rows}


def table_classes(file: File) -> set[tuple[str, str]]:
    """Each database table's name with the model class that declares it."""
    return {
        (name, statement.owner)
        for statement in file.statements
        if "__tablename__" in statement.binds
        for name in statement.uses - {"__tablename__"}
    }


def put_file(database: sqlite3.Connection, path: str, blob: str, file: File, tables: set[str]) -> None:
    """Store what ``path`` defines. ``tables``: the words worth keeping out of its strings."""
    identity = database.execute(
        "INSERT INTO file (path, module, blob) VALUES (?, ?, ?)", (path, module_name(path), blob)
    ).lastrowid
    for code in file.code:
        binds = json.dumps(sorted(code.binds))
        bases = json.dumps(sorted(code.uses)) if code.declares_class else None
        last = code.owner.rpartition(".")[2]
        digest = code.digest[:16]
        row = (identity, code.owner, last, code.is_function, code.declares_class, binds, bases, digest)
        inserted = database.execute(
            "INSERT INTO code (file, owner, last, is_function, declares_class, binds, bases, digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        ).lastrowid
        database.executemany("INSERT OR IGNORE INTO name (name) VALUES (?)", ((name,) for name in code.uses))
        database.executemany(
            "INSERT INTO uses SELECT id, ? FROM name WHERE name = ?", ((inserted, name) for name in code.uses)
        )
    rows = ((base, name, identity, bound) for base, name, bound in file.imports)
    database.executemany("INSERT INTO import VALUES (?, ?, ?, ?)", rows)
    rows = ((table, identity, owner) for table, owner in table_classes(file))
    database.executemany("INSERT OR IGNORE INTO model VALUES (?, ?, ?)", rows)
    rows = ((word, identity, owner) for word, owner in file.words if word in tables)
    database.executemany("INSERT INTO word VALUES (?, ?, ?)", rows)


def remove_files(database: sqlite3.Connection, paths: Iterable[str]) -> None:
    database.execute("CREATE TEMP TABLE gone (file INTEGER PRIMARY KEY)")
    database.executemany("INSERT INTO gone SELECT id FROM file WHERE path = ?", ((path,) for path in paths))
    if database.execute("SELECT count(*) FROM gone").fetchone()[0]:
        database.execute("DELETE FROM uses WHERE code IN (SELECT id FROM code WHERE file IN gone)")
        for table in ("code", "import", "word", "model"):
            database.execute(f"DELETE FROM {table} WHERE file IN gone")  # noqa: S608 - fixed names
        database.execute("DELETE FROM file WHERE id IN gone")
    database.execute("DROP TABLE gone")


def sync(database: sqlite3.Connection, root: Path = ROOT) -> None:
    """Make what the map says about source files match the tree. What tests entered stays as recorded."""
    known = dict(database.execute("SELECT path, blob FROM file"))
    current = {path: blob for path, blob in blobs(root).items() if path.endswith(".py")}
    remove_files(database, [path for path, blob in known.items() if current.get(path) != blob])
    changed = {}
    for path, blob in current.items():
        if known.get(path) != blob:
            with contextlib.suppress(SyntaxError, UnicodeDecodeError, FileNotFoundError):
                changed[path] = blob, read_path(path, (root / path).read_text(encoding="utf-8"))
    tables = {table for (table,) in database.execute("SELECT DISTINCT name FROM model")}
    tables.update(table for _, file in changed.values() for table, _ in table_classes(file))
    for path, (blob, file) in changed.items():
        put_file(database, path, blob, file, tables)
    database.commit()


def function_of(test: str) -> tuple[str, str]:
    """The path and the qualified name of the function that a pytest name stands for."""
    path, _, name = test.partition("::")
    return path, name.partition("[")[0].replace("::", ".")


def code_of_tests(database: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """Each test function in the tree, by path and qualified name: a digest of its body, signature and decorators."""
    digests: dict[tuple[str, str], list[str]] = defaultdict(list)
    for path, owner, digest in database.execute(
        "SELECT path, owner, digest FROM code JOIN file ON file.id = code.file "
        "WHERE path GLOB 'tests/*' AND last GLOB 'test_*' ORDER BY digest"
    ):
        digests[(path, owner)].append(digest)
    return {test: " ".join(found) for test, found in digests.items()}


@dataclass
class Recording:
    """Everything that the recording processes wrote."""

    # Test name -> the functions it entered and the files it read.
    entries: dict[str, set[tuple[str, str]]] = field(default_factory=lambda: defaultdict(set))
    collected: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, directory: Path) -> Recording:
        recording = cls()
        for path in directory.rglob("*.json"):
            part = json.loads(path.read_text(encoding="utf-8"))
            entries = [(file, name) for file, name in part["entries"]]
            for test, ids in part["tests"].items():
                recording.entries[test].update(entries[index] for index in ids)
            recording.collected.update(part["collected"])
            recording.failed.update(part["failed"])
        for path in directory.rglob("*.jsonl"):
            test, *lines = path.read_text(encoding="utf-8").split("\n")
            for line in lines:
                with contextlib.suppress(ValueError):  # a killed process can leave half a line
                    file, name = json.loads(line)
                    recording.entries[json.loads(test)].add((file, name))
        return recording


def build(output: Path, directory: Path, root: Path = ROOT) -> None:
    recording = Recording.load(directory)
    recorded = recording.entries
    if not recording.collected:
        raise SystemExit("no test was recorded")
    if len(recording.failed) > MOST_FAILURES:
        raise SystemExit(f"{len(recording.failed)} tests failed, which is more than Python 3.12 explains")
    # A worker that died took its recordings along. Tests missing from the map would look unaffected by everything.
    if missing := recording.collected - recorded.keys():
        raise SystemExit(f"{len(missing)} of {len(recording.collected)} tests were not recorded: {sorted(missing)[:5]}")
    # A test that failed may have stopped halfway. Leave it out, like a test that is newer than the map.
    names = sorted(recording.collected - recording.failed)
    identities = {test: index for index, test in enumerate(names)}
    modules: dict[str, set[int]] = defaultdict(set)
    for test, index in identities.items():
        modules[test.partition("::")[0]].add(index)
    entered: dict[tuple[str, str], set[int]] = defaultdict(set)
    for test, entries in recorded.items():
        if test in identities:
            for entry in entries:
                entered[entry].add(identities[test])
        elif test.startswith(LOAD):
            # A file that a test module reads while it loads belongs to all of its tests.
            for path, name in entries:
                if name == READ:
                    entered[(path, name)] |= modules[test.removeprefix(LOAD)]
    output.unlink(missing_ok=True)
    database = sqlite3.connect(output)
    database.executescript(SCHEMA)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    database.execute("INSERT INTO about VALUES (?, ?)", (commit, time.time()))
    database.executemany(
        "INSERT INTO test VALUES (?, ?, ?)",
        ((index, test, test.partition("::")[0]) for test, index in identities.items()),
    )
    database.executemany(
        "INSERT INTO entered VALUES (?, ?, ?, ?)",
        ((path, name, len(tests), pack(tests)) for (path, name), tests in entered.items() if tests),
    )
    sync(database, root)
    # What the recorded commit had, which later syncs leave alone.
    database.execute(
        "INSERT INTO recorded SELECT path, blob, coalesce((SELECT json_group_array(owner) FROM code "
        "WHERE code.file = file.id AND is_function), '[]') FROM file"
    )
    failed = {function_of(test) for test in recording.failed}
    database.executemany(
        "INSERT INTO recorded_test VALUES (?, ?, ?)",
        ((*test, code) for test, code in code_of_tests(database).items() if test not in failed),
    )
    database.execute(f"PRAGMA user_version = {VERSION}")
    database.commit()
    database.execute("VACUUM")
    print(f"{len(names)} tests, and {len(recording.failed)} that failed and are left out")
    print(f"{len(entered)} functions and files, {output.stat().st_size >> 20} MiB")


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
