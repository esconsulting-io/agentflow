"""Hash staged files without reading the whole file into memory."""

import hashlib
from pathlib import Path


def file_sha256(file_path: str) -> str:
    """The SHA-256 hex digest of a local file."""
    with Path(file_path).open("rb") as original:
        return hashlib.file_digest(original, "sha256").hexdigest()
