"""Keep the databases that tests clone, and reuse each one only while everything it was built from is unchanged.

There are two kinds: a ``template`` with every migration applied, and a ``source``, which is a copy of a template with
the system catalog synced. Their builds run with ``recorded_inputs/`` on ``PYTHONPATH``, so every file they read and
every directory they listed is known, including those read by imports inside functions. ``kept.json`` holds that for
each database. A database it does not describe is dropped: its build was interrupted.

Two things outside this module have to hold:

- The sources do not change during a run: ``host.py`` copies them into the container before it and holds a lock.
- Dependencies do not change under a kept database: a new ``uv.lock`` makes a new image, and with it new containers,
  whose PostgreSQL starts empty in memory.
"""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any
import uuid

from scripts.local_tests.test_map import ROOT, blobs

KINDS = ("template", "source")
# The most recently used of each kind. Switching between branches then needs no rebuild.
KEPT = 4
_PREFIX = {"template": "tenant-template-kept-", "source": "session-source-kept-"}

# Kind -> database name -> what it was built from, the most recently used last.
Kept = dict[str, dict[str, dict[str, Any]]]


def _tree(root: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """The content of every tracked file, and the tracked names in every directory."""
    files = blobs(root)
    directories: dict[str, set[str]] = defaultdict(set)
    for path in files:
        while path:
            parent, _, name = path.rpartition("/")
            directories[parent].add(name)
            path = parent
    return files, {path: sorted(names) for path, names in directories.items()}


def _load(state: Path) -> Kept:
    path = state / "kept.json"
    return json.loads(path.read_text()) if path.exists() else {kind: {} for kind in KINDS}


def choose(state: Path, existing: set[str], root: Path = ROOT) -> tuple[str, str]:
    """A template and a source for this tree: kept ones that still match it, or new names for databases to build."""
    files, directories = _tree(root)
    kept = _load(state)
    chosen: list[str] = []
    for kind in KINDS:
        of_kind = kept[kind] = {name: inputs for name, inputs in kept[kind].items() if name in existing}
        match = next(
            (
                name
                for name, inputs in reversed(of_kind.items())
                if inputs["template"] == (chosen[0] if chosen else None)
                and all(files.get(path) == blob for path, blob in inputs["files"].items())
                and all(directories.get(path) == names for path, names in inputs["directories"].items())
            ),
            None,
        )
        if match:
            of_kind[match] = of_kind.pop(match)
        chosen.append(match or _PREFIX[kind] + uuid.uuid4().hex[:12])
        for name in list(of_kind)[:-KEPT]:
            del of_kind[name]
    (state / "kept.json").write_text(json.dumps(kept))
    return chosen[0], chosen[1]


def remember(state: Path, names: tuple[str, str], records: Path, existing: set[str], root: Path = ROOT) -> None:
    """Describe the databases this run built, from what their builds recorded in ``records``."""
    files, directories = _tree(root)
    kept = _load(state)
    for kind, name in zip(KINDS, names, strict=True):
        if name in kept[kind] or name not in existing:
            continue
        read: set[str] = set()
        listed: set[str] = set()
        own = [*records.glob(f"{kind}/*.json")]
        if not own:
            # Nothing says what it was built from, so it cannot be shown to be current. The next run drops it.
            continue
        # The process that starts both builds writes to ``records`` itself.
        for path in (*records.glob("*.json"), *own):
            part = json.loads(path.read_text())
            read.update(part["files"])
            listed.update(part["directories"])
        kept[kind][name] = {
            "template": names[0] if kind == "source" else None,
            # A file the build looked for and did not find is ``None``: adding it later changes the build.
            "files": {path: files.get(path) for path in _inside(root, read) if "__pycache__" not in path},
            "directories": {path: directories[path] for path in _inside(root, listed) if path in directories},
        }
    (state / "kept.json").write_text(json.dumps(kept))


def _inside(root: Path, paths: set[str]) -> list[str]:
    prefix = f"{root}/"
    return sorted(f"{path}/".removeprefix(prefix).rstrip("/") for path in paths if f"{path}/".startswith(prefix))


def described(state: Path) -> set[str]:
    return {name for of_kind in _load(state).values() for name in of_kind}
