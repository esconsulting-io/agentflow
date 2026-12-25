"""Every top-level framework package must import first in a fresh interpreter.

Extension packages and their tests import framework modules directly rather than
through ``main``, so a module-level import cycle that only ``main``'s import order
happens to mask breaks them at collection time.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
REPO_TOP_LEVEL_NAMES = (
    "agentflow_core",
    "agents",
    "app",
    "config",
    "connection_providers",
    "content_packs",
    "framework",
    "main",
    "prompts",
    "tools",
)
FRAMEWORK_PACKAGES = sorted(
    f"agentflow_core.{path.name}"
    for path in (REPO_ROOT / "agentflow_core").iterdir()
    if path.is_dir() and any(path.glob("*.py"))
)
_DRIVER = """
import importlib
import sys

repo_names = set(sys.argv[1].split(","))
preloaded_repo_modules = sorted(m for m in sys.modules if m.split(".")[0] in repo_names)
if preloaded_repo_modules:
    raise SystemExit(f"repo modules loaded before import: {preloaded_repo_modules}")
importlib.import_module(sys.argv[2])
"""


def _import_package(package: str) -> str | None:
    try:
        result = subprocess.run(
            [sys.executable, "-c", _DRIVER, ",".join(REPO_TOP_LEVEL_NAMES), package],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
        )
    except subprocess.TimeoutExpired:
        return f"{package}: import exceeded 60 seconds"
    if result.returncode:
        return f"{package}: {result.stderr[-2000:] or result.stdout[-2000:]}"
    return None


def test_each_framework_package_imports_in_a_fresh_interpreter() -> None:
    assert "agentflow_core.identity" in FRAMEWORK_PACKAGES
    # Preloading tracing/network libraries before os.fork can inherit their
    # thread/lock state. Execute a new interpreter for each package instead.
    with ThreadPoolExecutor(max_workers=4) as executor:
        failures = [failure for failure in executor.map(_import_package, FRAMEWORK_PACKAGES) if failure]
    assert failures == [], "\n".join(failures)


def test_transcript_readers_import_without_loading_provider_runtime():
    """Transcript readers and extension tool registration work before provider setup."""
    script = (
        "import sys\n"
        "from agentflow_core.conversations import history_rebuilder\n"
        "from agentflow_core.tools import result_serialization\n"
        "from agentflow_core.extensions.api import llm, tools\n"
        "assert not {'litellm', 'agentflow_core.llm.litellm_service'}.intersection(sys.modules)\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)


def test_attachment_admission_imports_without_storage_or_parser_backends():
    """Attachment policy is used before a tenant or an extraction backend is selected."""
    script = (
        "import sys\n"
        "from agentflow_core import attachment_policy\n"
        "loaded = {'boto3', 'sqlalchemy', 'pypdfium2'}.intersection(sys.modules)\n"
        "assert not loaded, sorted(loaded)\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)


def test_logging_does_not_bootstrap_optional_telemetry_context():
    script = (
        "import sys\n"
        "import agentflow_core.observability.enhanced_logger\n"
        "assert not {'agentflow_core.observability.metrics', "
        "'agentflow_core.context.tool_context'}.intersection(sys.modules)\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)


def test_cancellation_storage_does_not_start_the_agent_worker():
    script = (
        "import sys\n"
        "import agentflow_core.batch.subtree_cancellation\n"
        "assert not {'agentflow_core.batch.processor', 'agentflow_core.workers.agent_jobs', "
        "'agentflow_core.workers.background_execution', 'agentflow_core.agents.agent_factory', "
        "'agentflow_core.llm.litellm_service'}.intersection(sys.modules)\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)


def test_framework_root_imports_only_standard_library_modules():
    script = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import agentflow_core\n"
        "loaded = {mod for mod in set(sys.modules) - before if mod.partition('.')[0] not in sys.stdlib_module_names}\n"
        "assert loaded == {'agentflow_core', 'agentflow_core._legacy_names', "
        "'agentflow_core._exports'}, sorted(loaded)\n"
    )
    subprocess.run([sys.executable, "-S", "-c", script], cwd=REPO_ROOT, check=True)
