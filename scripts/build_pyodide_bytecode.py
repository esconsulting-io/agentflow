"""Build the Pyodide archives that ship with precompiled bytecode beside their source.

Usage: ``uv run --no-project --python 3.14.8 python -I scripts/build_pyodide_bytecode.py [--check]``

``agentflow_core/sandbox/pyodide/assets.json`` names each archive's upstream original and its
sha256. This script downloads those
originals, adds the compiled form of every Python file, and writes the archives and their new sha256 values. With
``--check`` it writes nothing and fails if a rebuild differs from the committed archives or the manifest.

The sandbox's Python ignores bytecode of another version without an error, and does not compare bytecode with the
source beside it. So the script runs only on the exact CPython the manifest pins, and the output is the same on every
run. Compression also has to match, so use the CPython build uv installs.
"""

from __future__ import annotations

import hashlib
from importlib import util as importlib_util
import io
import json
import marshal
from pathlib import Path, PurePosixPath
import platform
import sys
import tarfile
from types import CodeType
from typing import Any, cast
import urllib.request
import zipfile

PYODIDE_SOURCE_DIR = Path(__file__).resolve().parent.parent / "agentflow_core/sandbox" / "pyodide"
MANIFEST_PATH = PYODIDE_SOURCE_DIR / "assets.json"
DOWNLOAD_TIMEOUT_SECONDS = 120
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
# PEP 552: hash-based, and not checked against the source at import.
UNCHECKED_HASH_FLAGS = (1).to_bytes(4, "little")


def _download(url: str, expected_sha256: str) -> bytes:
    if not url.startswith("https://"):
        raise SystemExit(f"Refusing non-HTTPS asset URL {url!r}")
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:  # noqa: S310  # nosec B310
        data = response.read()
    _require_sha256(url, data, expected_sha256)
    return data


def _require_sha256(name: str, data: bytes, expected: str) -> None:
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SystemExit(f"Checksum mismatch for {name}: expected {expected}, got {actual}")


def _require_pinned_python(pin: dict[str, str]) -> None:
    magic = importlib_util.MAGIC_NUMBER.hex()
    running = (platform.python_implementation(), platform.python_version(), magic)
    if running != ("CPython", pin["cpython_version"], pin["magic_number"]):
        raise SystemExit(
            f"Bytecode must be built with CPython {pin['cpython_version']} (bytecode version {pin['magic_number']}), "
            f"not {running[0]} {running[1]} ({magic})"
        )


def _compiled_location(archive: str, source: str) -> tuple[str, str]:
    """Return where Python looks for ``source``'s bytecode in ``archive``, and the path it runs the source from."""
    if archive.endswith(".zip"):
        return f"{source}c", f"/lib/python{sys.version_info.major}{sys.version_info.minor}.zip/{source}"
    site_packages = f"/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    path = PurePosixPath(source)
    compiled = path.parent / "__pycache__" / f"{path.stem}.{sys.implementation.cache_tag}.pyc"
    return str(compiled), f"{site_packages}/{source}"


class _Canonical:
    """Rebuild one file's code so that ``marshal`` writes the same bytes on every machine.

    Python shares equal strings and tuples with whatever the running interpreter already holds, and ``marshal`` records
    that sharing. Here every string is interned, and equal strings, bytes, tuples and sets are one object.
    """

    def __init__(self) -> None:
        # Also keeps every object alive, so no id is used twice and all are marked as shareable.
        self._objects: dict[tuple[type, object], object] = {}

    def of(self, value: object) -> object:
        if isinstance(value, CodeType):
            return self._code(value)
        if isinstance(value, str):
            value = sys.intern(value)
            return self._objects.setdefault((str, value), value)
        if isinstance(value, bytes):
            return self._objects.setdefault((bytes, value), value)
        if isinstance(value, tuple):
            return self._tuple(value)
        if isinstance(value, frozenset):
            items = [self.of(item) for item in value]
            return self._objects.setdefault((frozenset, frozenset(map(id, items))), frozenset(items))
        return self._objects.setdefault((type(value), id(value)), value)

    def _tuple(self, value: tuple[object, ...]) -> tuple[object, ...]:
        items = tuple(self.of(item) for item in value)
        return cast("tuple[object, ...]", self._objects.setdefault((tuple, tuple(map(id, items))), items))

    def _code(self, code: CodeType) -> CodeType:
        fields = ("co_filename", "co_name", "co_qualname", "co_names", "co_varnames", "co_cellvars", "co_freevars")
        fields += ("co_consts", "co_linetable", "co_exceptiontable")
        replacements: dict[str, Any] = {field: self.of(getattr(code, field)) for field in fields}
        rebuilt = code.replace(**replacements)
        self._objects[CodeType, id(rebuilt)] = rebuilt
        return rebuilt


def _bytecode(source: bytes, filename: str) -> bytes:
    code = compile(source, filename, "exec", dont_inherit=True, optimize=0)
    canonical = _Canonical()
    rebuilt = canonical.of(code)
    if rebuilt != code:
        raise SystemExit(f"Rebuilding the code of {filename} changed it")
    header = importlib_util.MAGIC_NUMBER + UNCHECKED_HASH_FLAGS + importlib_util.source_hash(source)
    return header + marshal.dumps(rebuilt)


def build_archive(name: str, original: bytes) -> bytes:
    """Return ``original`` with every file unchanged and the bytecode of each Python file added."""
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(original)) as upstream,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as built,
    ):
        for item in upstream.infolist():
            if item.is_dir():
                continue
            data = upstream.read(item)
            entries = [(item.filename, data)]
            if item.filename.endswith(".py"):
                compiled_name, filename = _compiled_location(name, item.filename)
                entries.append((compiled_name, _bytecode(data, filename)))
            for entry_name, entry_data in entries:
                entry = zipfile.ZipInfo(entry_name, ZIP_EPOCH)
                entry.external_attr = item.external_attr
                built.writestr(entry, entry_data, compress_type=zipfile.ZIP_DEFLATED)
    return output.getvalue()


def main(check: bool) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    _require_pinned_python(manifest["bytecode"])
    runtime = manifest["runtime_archive"]
    problems = []
    with tarfile.open(fileobj=io.BytesIO(_download(runtime["url"], runtime["sha256"])), mode="r:gz") as archive:
        for name, spec in manifest["files"].items():
            if "upstream" not in spec:
                continue
            upstream = spec["upstream"]
            if "archive_member" in upstream:
                member = archive.extractfile(upstream["archive_member"])
                if member is None:
                    raise SystemExit(f"Archive member {upstream['archive_member']!r} is not a regular file")
                original = member.read()
                _require_sha256(name, original, upstream["sha256"])
            else:
                original = _download(upstream["url"], upstream["sha256"])
            built = build_archive(name, original)
            digest = hashlib.sha256(built).hexdigest()
            path = PYODIDE_SOURCE_DIR / spec["vendored_path"]
            if not check:
                path.write_bytes(built)
                spec["sha256"] = digest
            elif digest != spec["sha256"]:
                problems.append(f"{name}: the manifest pins {spec['sha256']}, a rebuild gives {digest}")
            elif path.read_bytes() != built:
                problems.append(f"{name}: the committed archive differs from a rebuild")
            print(f"{name}: {len(original):,} -> {len(built):,} bytes, sha256 {digest}")
    if problems:
        raise SystemExit("\n".join(problems))
    if not check:
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--check"]):
        raise SystemExit("usage: build_pyodide_bytecode.py [--check]")
    main(check=bool(sys.argv[1:]))
