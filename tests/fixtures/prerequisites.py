"""External test prerequisites: a selected test whose prerequisite is missing fails; it never skips.

CI provisions every prerequisite named here for the shards that select the
tests using it (see ``.github/workflows/ci.yml`` and
``.github/actions/test-environment/action.yml``). Prerequisites are read when a
test runs, never at import or collection time, so collecting ``tests/``
without them still succeeds.

Call the ``require_*`` helpers from a test, fixture, or helper body. Modules
that gate every test on a binary declare it with
``pytest.mark.usefixtures("deno_executable")`` (or ``deno_sandbox_runtime`` /
``pyodide_assets``) after importing the fixture.
"""

from __future__ import annotations

import os
import shutil

import pytest


def _missing(message: str) -> None:
    pytest.fail(f"Prerequisite missing: {message}", pytrace=False)


def require_env(name: str, purpose: str) -> str:
    """Return environment variable ``name``; fail the test, naming it and ``purpose``, when it is unset or empty."""
    value = os.environ.get(name)
    if not value:
        _missing(f"{name} must be set: {purpose}.")
    return value


# The root conftest removes REDIS_URL inside every test so nothing reaches Redis by accident. Tests that
# exercise a real Redis use the URL the session was started with, captured when this module is imported
# (the root conftest imports it before any test runs).
_SESSION_REDIS_URL = os.environ.get("REDIS_URL")


def require_session_redis_url(purpose: str) -> str:
    """The Redis URL CI provided for the session; fail the test, naming ``purpose``, when there is none."""
    if not _SESSION_REDIS_URL:
        _missing(f"REDIS_URL must be set when the test session starts: {purpose}.")
    return _SESSION_REDIS_URL


def session_tenant() -> str:
    """The tenant database the test session provisioned (``TENANT``; tests/fixtures/session_database.py)."""
    return require_env(
        "TENANT",
        "it names the database the test session provisions when DATABASE_URL is set "
        "(tests/fixtures/session_database.py)",
    )


def require_binary(name: str, purpose: str) -> str:
    """Return the path of executable ``name`` on PATH; fail the test when it is absent."""
    path = shutil.which(name)
    if path is None:
        _missing(f"the {name!r} executable must be on PATH: {purpose}.")
    return path


def require_deno_executable() -> str:
    """Return the Deno binary the sandbox resolves; fail the test when it is absent."""
    from framework.tools.sandbox.deno_argv import deno_executable_ready, resolve_deno_path

    if not deno_executable_ready():
        _missing(
            f"Deno executable not found at {resolve_deno_path()!r}. Set AGENTFLOW_DENO_PATH to a Deno binary "
            "(CI installs one through .github/actions/test-environment)."
        )
    return resolve_deno_path()


@pytest.fixture
def deno_executable() -> str:
    """The Deno binary sandbox tool discovery and parsing shell out to."""
    return require_deno_executable()


@pytest.fixture
def deno_sandbox_runtime() -> None:
    """Deno plus the sandbox runner entry point the Deno executor runs."""
    from framework.tools.sandbox.deno_argv import resolve_runner_entry

    require_deno_executable()
    entry = resolve_runner_entry()
    if not os.path.isfile(entry):
        _missing(f"the Deno sandbox runner entry {entry!r} does not exist; set AGENTFLOW_SANDBOX_RUNNER_ENTRY.")


@pytest.fixture
def pyodide_assets() -> str:
    """The verified Pyodide asset directory the Python sandbox loads."""
    from framework.tools.sandbox.pyodide_assets import PyodideAssetError, require_pyodide_dir

    try:
        return require_pyodide_dir()
    except PyodideAssetError as exc:
        _missing(
            f"Pyodide assets are not provisioned ({exc}). Run scripts/fetch_pyodide_assets.py and set "
            "AGENTFLOW_PYODIDE_DIR to its output directory."
        )
        raise  # unreachable: pytest.fail raises
