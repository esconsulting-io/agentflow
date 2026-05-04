"""Workspace path/extension validation regression tests.

Locks in the bugbot fixes:

- The extension allowlist must not be bypassed by extensionless filenames
  (``Makefile``, ``credentials``, ``script``) for file operations.
- Directory operations like ``list_directory(".")`` keep working —
  the validator only requires extensions when the caller is operating
  on a file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.basic.file_operations import _validate_workspace_file_path

pytestmark = pytest.mark.unit


def test_file_validation_rejects_extensionless_filenames() -> None:
    """Bugbot finding: ``Makefile`` / ``credentials`` slipped past the
    allowlist because the gate was ``if candidate.suffix and ...``."""
    for name in ("Makefile", "credentials", "script", "Dockerfile"):
        with pytest.raises(ValueError, match="extension"):
            _validate_workspace_file_path(Path(name), original_path=name, require_extension=True)


def test_file_validation_rejects_disallowed_extensions() -> None:
    with pytest.raises(ValueError, match="extension"):
        _validate_workspace_file_path(Path("payload.exe"), original_path="payload.exe", require_extension=True)


def test_file_validation_accepts_allowed_extensions() -> None:
    for name in ("notes.md", "data.csv", "config.yaml", "page.html"):
        # No exception → pass.
        _validate_workspace_file_path(Path(name), original_path=name, require_extension=True)


def test_directory_validation_allows_extensionless_paths() -> None:
    """``list_directory(".")`` and other directory ops don't require an
    extension. The validator's ``require_extension=False`` branch is the
    opt-out for those callers."""
    for name in (".", "subdir", "nested/path"):
        _validate_workspace_file_path(Path(name), original_path=name, require_extension=False)


def test_directory_validation_still_rejects_disallowed_extensions() -> None:
    """Directory paths CAN be extensionless, but if a suffix is present
    we still enforce the allowlist — defense against
    ``list_directory("payload.exe")`` slipping by pre-resolution."""
    with pytest.raises(ValueError, match="extension"):
        _validate_workspace_file_path(
            Path("payload.exe"),
            original_path="payload.exe",
            require_extension=False,
        )


def test_validation_rejects_disallowed_path_parts() -> None:
    """Pre-existing behaviour preserved alongside the extension fix."""
    for name in (".env", "secrets/.env/db.txt", "../escape.txt", ".git/config.yaml"):
        with pytest.raises(ValueError, match="Hidden|environment|internal"):
            _validate_workspace_file_path(Path(name), original_path=name, require_extension=True)


def test_validation_rejects_oversize_path() -> None:
    long_name = "a" * 600 + ".md"
    with pytest.raises(ValueError, match="too long"):
        _validate_workspace_file_path(Path(long_name), original_path=long_name, require_extension=True)
