"""Startup import budget: core startup loads only the third-party packages ``verification/startup_imports.json`` lists.

Every AgentFlow process runs the same code-definition startup: the app (``agentflow_core/bootstrap/startup.py``), the
workers, and every pytest process (``tests/conftest.py`` ``pytest_configure``) register the bundled agents, load the
configured extensions, import every discovered tool module and load the artifact defaults. Whatever those modules
import at module scope is paid by every process, including each of the mutation gate's pytest runs, before a single
test or request runs. A heavyweight SDK that only one feature uses (LiteLLM, pandas, the PDF and DOCX renderers,
trafilatura ...) belongs behind that feature's call site instead.

This check runs that startup in a fresh interpreter and fails when it loads a third-party package outside the
budget, printing the first-party import chain that pulled it in. ``lazy`` names packages that must never load at
startup (with the reason); ``allowed`` is the ratchet of everything that may: a package that leaves startup is dropped
by ``--update``, and nothing but a reviewed edit adds one.

    python scripts/check_startup_imports.py            # check (schema-drift job, preflight)
    python scripts/check_startup_imports.py --update   # drop allowed packages that no longer load at startup
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[1]
BUDGET_PATH = _ROOT / "verification" / "startup_imports.json"
_CHILD_FLAG = "--child"
_TIMEOUT_SECONDS = 600
_CHAIN_FRAMES = 14
# Environment of the startup run: the code defaults, never a developer's .env or extension configuration.
_PASSED_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
_STARTUP_ENV = {
    "PYTHON_DOTENV_DISABLED": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "AWS_EC2_METADATA_DISABLED": "true",
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
}


def _child(root: Path) -> None:
    """Run core startup and print the loaded third-party tops and the chain that first loaded each one."""
    from scripts.cold_import_worker import first_party_tops, strip_editable_installs

    strip_editable_installs()
    tops = first_party_tops(root)
    chains: dict[str, list[str]] = {}
    before = {name.partition(".")[0] for name in sys.modules}

    class _ChainRecorder:
        """Record which first-party frames were importing when each third-party top was first looked up."""

        def find_spec(self, name: str, path=None, target=None):  # noqa: ANN001, ARG002 - importlib finder protocol
            top = name.partition(".")[0]
            if top not in tops and top not in chains and top not in sys.stdlib_module_names:
                frames = []
                frame = sys._getframe(1)
                while frame is not None:
                    file = Path(frame.f_code.co_filename)
                    if file != Path(__file__) and file.is_relative_to(root) and not file.is_relative_to(root / ".venv"):
                        frames.append(f"{file.relative_to(root).as_posix()}:{frame.f_lineno}")
                    frame = frame.f_back
                chains[top] = frames[:_CHAIN_FRAMES][::-1]
            return None

    sys.meta_path.insert(0, _ChainRecorder())

    from agentflow_core.artifacts.defaults import load_artifact_defaults
    from agentflow_core.bundled.agents import register_agent_implementations
    from agentflow_core.extensions.loader import load_configured_extensions
    from agentflow_core.observability.enhanced_logger import get_logger
    from agentflow_core.tools.discovery import import_tool_modules

    register_agent_implementations()
    load_configured_extensions()
    import_tool_modules()
    load_artifact_defaults()
    # Every process writes a log line, and the first one selects the observability backend.
    get_logger().warning("Startup finished")

    loaded = {
        name.partition(".")[0]
        for name in list(sys.modules)
        if not name.startswith("_") and name.partition(".")[0] not in tops and "__mypyc" not in name
    }
    third_party = sorted(top for top in loaded - before if top not in sys.stdlib_module_names)
    print(json.dumps({"third_party": third_party, "chains": {top: chains.get(top, []) for top in third_party}}))


def startup_imports(root: Path = _ROOT) -> dict[str, object]:
    env = {name: os.environ[name] for name in _PASSED_ENV if name in os.environ} | _STARTUP_ENV
    completed = subprocess.run(
        [sys.executable, "-E", "-s", "-m", "scripts.check_startup_imports", _CHILD_FLAG, str(root)],
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
        timeout=_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(f"startup imports: the startup run failed\n{completed.stderr[-4000:]}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


def load_budget(path: Path | None = None) -> dict[str, object]:
    return json.loads((path or BUDGET_PATH).read_text(encoding="utf-8"))


def write_budget(budget: dict[str, object], path: Path | None = None) -> None:
    (path or BUDGET_PATH).write_text(json.dumps(budget, indent=2) + "\n", encoding="utf-8")


def problems(found: dict[str, object], budget: dict[str, object]) -> list[str]:
    """One message per package that startup loaded outside the budget."""
    lazy: dict[str, str] = budget["lazy"]  # type: ignore[assignment]
    allowed = set(budget["allowed"])  # type: ignore[arg-type]
    chains: dict[str, list[str]] = found["chains"]  # type: ignore[assignment]
    messages = []
    for top in found["third_party"]:  # type: ignore[union-attr]
        if top in lazy:
            reason = f"must load lazily: {lazy[top]}"
        elif top not in allowed:
            reason = "is not in the startup budget"
        else:
            continue
        chain = "\n".join(f"    {frame}" for frame in chains.get(top) or ["(no first-party frame)"])
        messages.append(f"startup imports {top}, which {reason}. First-party import chain:\n{chain}")
    return messages


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [_CHILD_FLAG]:
        _child(Path(argv[1]))
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true", help="drop allowed packages that startup no longer loads")
    args = parser.parse_args(argv)

    found = startup_imports()
    budget = load_budget()
    loaded = set(found["third_party"])  # type: ignore[arg-type]
    failures = problems(found, budget)
    for message in failures:
        print(message)
        print(
            "  Fix: import the package where the feature uses it (with a LAYER-1[optional-sdk] waiver) or move "
            "the code that needs it out of the startup modules; never add a heavyweight SDK to the budget."
        )
    stale = sorted(set(budget["allowed"]) - loaded)  # type: ignore[arg-type]
    if args.update and stale:
        budget["allowed"] = sorted(set(budget["allowed"]) & loaded)  # type: ignore[arg-type]
        write_budget(budget)
        print(f"startup imports: dropped {len(stale)} package(s) startup no longer loads: {', '.join(stale)}")
    elif stale:
        print(f"startup imports: {len(stale)} allowed package(s) no longer load at startup; --update drops them")
    print(
        f"startup imports {'FAILED' if failures else 'hold'}: {len(loaded)} third-party package(s) at startup, "
        f"{len(budget['lazy'])} kept lazy"  # type: ignore[arg-type]
    )
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
