"""Assemble the pinned Pyodide assets listed in ``sandbox/pyodide/assets.json`` into a directory.

Usage: ``python -I scripts/fetch_pyodide_assets.py <destination>``

Runtime files are extracted from the Pyodide npm archive, which is downloaded. The standard
library and the package wheels, which hold precompiled bytecode (``scripts/build_pyodide_bytecode.py``), are copied from
``sandbox/pyodide/packages/``, which ships in the source tree and the Core wheel. Every byte is checked against the
manifest's sha256 before it is written. An existing destination that already holds exactly the manifest's files with
matching digests is left untouched; any other existing destination is an error. The script uses only the standard
library so it runs in a bare Docker build stage.
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import urllib.request

PYODIDE_SOURCE_DIR = Path(__file__).resolve().parent.parent / "sandbox" / "pyodide"
MANIFEST_PATH = PYODIDE_SOURCE_DIR / "assets.json"
DOWNLOAD_TIMEOUT_SECONDS = 120


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _download(url: str, expected_sha256: str) -> bytes:
    if not url.startswith("https://"):
        raise SystemExit(f"Refusing non-HTTPS asset URL {url!r}")
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:  # noqa: S310  # nosec B310
        data = response.read()
    actual = _sha256(data)
    if actual != expected_sha256:
        raise SystemExit(f"Checksum mismatch for {url}: expected {expected_sha256}, got {actual}")
    return data


def _read_vendored(relative_path: str, expected_sha256: str) -> bytes:
    path = PYODIDE_SOURCE_DIR / relative_path
    data = path.read_bytes()
    actual = _sha256(data)
    if actual != expected_sha256:
        raise SystemExit(f"Checksum mismatch for {path}: expected {expected_sha256}, got {actual}")
    return data


def _destination_matches(destination: Path, files: dict[str, dict[str, str]]) -> bool:
    present = {path.name for path in destination.iterdir()}
    if present != set(files):
        return False
    return all(_sha256((destination / name).read_bytes()) == spec["sha256"] for name, spec in files.items())


def fetch(destination: Path) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    files: dict[str, dict[str, str]] = manifest["files"]
    if destination.exists():
        if destination.is_dir() and _destination_matches(destination, files):
            print(f"Pyodide {manifest['pyodide_version']} assets already present in {destination}")
            return
        raise SystemExit(f"{destination} exists but does not hold exactly the pinned Pyodide assets; remove it first")

    archive_spec = manifest["runtime_archive"]
    archive_bytes = _download(archive_spec["url"], archive_spec["sha256"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".pyodide-assets-", dir=destination.parent))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            for name, spec in files.items():
                if "archive_member" in spec:
                    member = archive.extractfile(spec["archive_member"])
                    if member is None:
                        raise SystemExit(f"Archive member {spec['archive_member']!r} is not a regular file")
                    data = member.read()
                    actual = _sha256(data)
                    if actual != spec["sha256"]:
                        raise SystemExit(f"Checksum mismatch for {name}: expected {spec['sha256']}, got {actual}")
                else:
                    data = _read_vendored(spec["vendored_path"], spec["sha256"])
                (staging / name).write_bytes(data)
        staging.chmod(0o755)
        staging.rename(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(f"Fetched Pyodide {manifest['pyodide_version']} assets into {destination}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: fetch_pyodide_assets.py <destination>")
    fetch(Path(sys.argv[1]).resolve())
