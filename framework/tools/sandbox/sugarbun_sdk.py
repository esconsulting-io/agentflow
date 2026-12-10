"""The ``@agentflow/sandbox`` SDK as a SugarBun virtual module, and the SugarBun package loader."""

from __future__ import annotations

import functools
import importlib
import os
from pathlib import Path
import shutil
from types import ModuleType

from config.settings import settings

AGENTFLOW_SANDBOX_MODULE = "@agentflow/sandbox"
# Installs a ``fetch`` that sends every request to the host as ``http.request``; every toolkit bundle imports it.
AGENTFLOW_FETCH_MODULE = "@agentflow/sandbox/fetch"

_SDK_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "sandbox", "agentflow-sandbox", "sdk")
)
_SDK_PATH = os.path.join(_SDK_DIR, "integration.ts")
_FETCH_PATH = os.path.join(_SDK_DIR, "fetch.ts")


class SugarbunUnavailable(RuntimeError):
    """The SugarBun Python package or CLI is not installed on this host."""


def import_sugarbun() -> ModuleType:
    """Import the ``sugarbun`` package, which drives the CLI that inspects, bundles and runs tools."""
    try:
        return importlib.import_module("sugarbun")
    except ImportError as exc:
        raise SugarbunUnavailable("Customer JavaScript tools require the sugarbun Python package and CLI") from exc


def sugarbun_runtime_ready() -> bool:
    """Whether the package imports and its CLI is on disk, resolved in SugarBun's own order."""
    try:
        sugarbun = import_sugarbun()
    except SugarbunUnavailable:
        return False
    configured = settings.SUGARBUN_CLI
    if configured:
        return os.path.isfile(configured)
    package_file = sugarbun.__file__
    bundled = package_file is not None and (Path(package_file).with_name("_bin") / "sugarbun").is_file()
    return bundled or shutil.which("sugarbun") is not None


@functools.cache
def agentflow_sandbox_sdk_module_source() -> str:
    """Return the SDK source SugarBun bundles for imports of ``@agentflow/sandbox``."""
    with open(_SDK_PATH, encoding="utf-8") as handle:
        return handle.read()


@functools.cache
def agentflow_fetch_module_source() -> str:
    """Return the host-mediated ``fetch`` SugarBun bundles for ``@agentflow/sandbox/fetch``."""
    with open(_FETCH_PATH, encoding="utf-8") as handle:
        return handle.read()


def agentflow_sandbox_virtual_modules() -> dict[str, str]:
    return {
        AGENTFLOW_SANDBOX_MODULE: agentflow_sandbox_sdk_module_source(),
        AGENTFLOW_FETCH_MODULE: agentflow_fetch_module_source(),
    }


def toolkit_bundle_source(source: str) -> str:
    """The module SugarBun bundles for a toolkit: its source plus the host ``fetch``.

    Static imports run before the module body wherever they appear, so appending the import keeps the source's line
    numbers in errors and still replaces ``fetch`` before any tool code runs.
    """
    return f'{source}\nimport "{AGENTFLOW_FETCH_MODULE}";\n'


def sugarbun_source_name(filename: str) -> str:
    """Map an AgentFlow module filename onto a name SugarBun bundles; the suffix selects TS or JS parsing."""
    if filename.endswith(".tsx"):
        raise ValueError("Toolkit modules cannot use .tsx; use .ts or .js")
    for suffix in (".js", ".mjs", ".cjs"):
        if filename.endswith(suffix):
            return f"toolkit{suffix}"
    return "toolkit.ts"


__all__ = [
    "AGENTFLOW_FETCH_MODULE",
    "AGENTFLOW_SANDBOX_MODULE",
    "SugarbunUnavailable",
    "agentflow_fetch_module_source",
    "agentflow_sandbox_sdk_module_source",
    "agentflow_sandbox_virtual_modules",
    "import_sugarbun",
    "sugarbun_runtime_ready",
    "sugarbun_source_name",
    "toolkit_bundle_source",
]
