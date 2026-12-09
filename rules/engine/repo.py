"""The checkout the engine reads: file listing by scope, cached parsed sources, and the branch diff."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache
import os
from pathlib import Path
import re
import subprocess

from rules.engine.api import Scope, SourceFile

ROOT = Path(__file__).resolve().parents[2]
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache"})


@dataclass(frozen=True)
class BranchFiles:
    """Files this branch changes against its merge base: ``new`` ones it adds or renames into place, and ``other``
    ones it modifies, deletes or renames away. Unfiltered: each rule keeps the ones in its scope."""

    new: frozenset[str] = frozenset()
    other: frozenset[str] = frozenset()


class Repo:
    def __init__(self, root: Path = ROOT) -> None:
        self.root = root.resolve()
        self._sources: dict[str, SourceFile] = {}
        self._listing: dict[str, list[str]] = {}

    def reset(self) -> None:
        """Forget cached listings and sources (each run reads the tree afresh)."""
        self._sources.clear()
        self._listing.clear()

    # ------------------------------------------------------------------------------------------- files

    def _walk(self, top: str) -> list[str]:
        if top in self._listing:
            return self._listing[top]
        base = self.root / top if top else self.root
        found: list[str] = []
        if base.is_file():
            found.append(top)
        elif base.is_dir():
            for directory, dirs, files in os.walk(base):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".") or d == ".github")
                rel = Path(directory).relative_to(self.root).as_posix()
                prefix = "" if rel == "." else f"{rel}/"
                found.extend(prefix + name for name in sorted(files))
        self._listing[top] = found
        return found

    def files(self, scope: Scope) -> list[str]:
        roots = scope.roots()
        if "" in roots:
            roots = ("",)
        result = {path for top in roots for path in self._walk(top) if scope.matches(path)}
        return sorted(result)

    def resolve(self, raw: str) -> str | None:
        path = Path(raw)
        path = path.resolve() if path.is_absolute() else (self.root / raw).resolve()
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return None

    def expand(self, raws: list[str]) -> set[str]:
        """Repo-relative files under each of ``raws`` (files or directories)."""
        result: set[str] = set()
        for raw in raws:
            relative = self.resolve(raw)
            if relative is None:
                continue
            target = self.root / relative
            if target.is_dir():
                result.update(self._walk("" if relative == "." else relative))
            elif target.is_file():
                result.add(relative)
        return result

    # ----------------------------------------------------------------------------------------- sources

    def source(self, path: str) -> SourceFile:
        cached = self._sources.get(path)
        if cached is None:
            cached = SourceFile(path, (self.root / path).read_text(encoding="utf-8"))
            self._sources[path] = cached
        return cached

    def preload(self, paths: list[str]) -> None:
        """File opens dominate on slow volumes, so overlap them."""
        missing = [path for path in paths if path not in self._sources]
        with ThreadPoolExecutor(max_workers=16) as pool:
            for path, text in zip(
                missing, pool.map(lambda p: (self.root / p).read_text(encoding="utf-8"), missing), strict=True
            ):
                self._sources[path] = SourceFile(path, text)

    def cached_sources(self) -> dict[str, str]:
        """The text of every source read or added so far, by path."""
        return {path: file.source for path, file in self._sources.items()}

    def add_source(self, path: str, text: str) -> None:
        """Serve ``text`` for ``path`` without reading disk (fixtures, tests)."""
        self._sources[path] = SourceFile(path, text)

    # ----------------------------------------------------------------------------------------------- git

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, check=True).stdout

    def merge_base(self) -> str:
        base_ref = os.environ.get("RULES_BASE_REF") or os.environ.get("RATCHET_BASE_REF") or "origin/main"
        return self.git("merge-base", "HEAD", base_ref).strip()

    def branch_files(self) -> BranchFiles:
        try:
            status = self.git("diff", "--name-status", "-M", "--no-color", self.merge_base())
            untracked = self.git("ls-files", "--others", "--exclude-standard")
        except (subprocess.CalledProcessError, FileNotFoundError):
            return BranchFiles()
        new: set[str] = set(untracked.split("\n")) - {""}
        other: set[str] = set()
        for line in status.splitlines():
            kind, *paths = line.split("\t")
            if kind[:1] in {"A", "C"}:
                new.add(paths[-1])
            elif kind[:1] == "R":
                other.add(paths[0])
                new.add(paths[1])
            else:
                other.update(paths)
        return BranchFiles(new=frozenset(new), other=frozenset(other - new))

    def changed_lines(self) -> dict[str, set[int]]:
        """Lines added since the merge base, so new violations can be pointed at."""
        try:
            diff = self.git("diff", "-U0", "--no-color", self.merge_base())
        except (subprocess.CalledProcessError, FileNotFoundError):
            return {}
        changed: dict[str, set[int]] = {}
        current = None
        for line in diff.splitlines():
            if line.startswith("+++ "):
                current = line[6:] if line.startswith("+++ b/") else None
            elif line.startswith("@@") and current:
                match = re.search(r"\+(\d+)(?:,(\d+))?", line)
                if match:
                    start, length = int(match.group(1)), int(match.group(2) or 1)
                    changed.setdefault(current, set()).update(range(start, start + length))
        return changed


@cache
def default_repo() -> Repo:
    return Repo()
