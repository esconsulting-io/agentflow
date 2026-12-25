"""LAYER-2 cold-import gate: static import-time graph, cycle detection and the shrink-only baseline."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_cold_imports.py"
_spec = importlib.util.spec_from_file_location("check_cold_imports", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_cold_imports = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("check_cold_imports", check_cold_imports)  # dataclasses resolve annotations through it
_spec.loader.exec_module(check_cold_imports)

_KNOWN = {"pkg", "pkg.a", "pkg.b", "pkg.c", "pkg.d", "pkg.e", "pkg.sub", "pkg.sub.f"}


def test_only_imports_that_run_at_import_time_are_edges() -> None:
    source = textwrap.dedent(
        """
        from typing import TYPE_CHECKING
        import pkg.b
        from pkg import c
        from pkg.sub import f
        try:
            from pkg.d import thing
        except ImportError:
            pass
        if TYPE_CHECKING:
            from pkg.e import Hint

        class K:
            from pkg.e import ClassBodyImport

        def lazy():
            from pkg.e import inside_function
        """
    )

    edges = check_cold_imports.import_time_edges("pkg.a", source, _KNOWN)

    assert edges == {"pkg", "pkg.b", "pkg.c", "pkg.d", "pkg.e", "pkg.sub", "pkg.sub.f"}


def test_type_checking_and_function_imports_do_not_create_edges() -> None:
    source = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import pkg.b\ndef f():\n    import pkg.c\n"
    assert check_cold_imports.import_time_edges("pkg.a", source, _KNOWN) == set()


def test_cycles_are_strongly_connected_components() -> None:
    graph = {
        "a": {"b"},
        "b": {"c"},
        "c": {"a", "d"},
        "d": {"e"},
        "e": {"d"},
        "f": {"a"},
        "g": {"g"},
        "h": set(),
    }

    assert check_cold_imports.cycles(graph) == [["a", "b", "c"], ["d", "e"], ["g"]]


def test_a_module_joining_a_cycle_fails_and_update_only_drops(monkeypatch, tmp_path, capsys) -> None:
    baseline = tmp_path / "import_cycles.json"
    monkeypatch.setattr(check_cold_imports, "BASELINE_PATH", baseline)
    monkeypatch.setattr(check_cold_imports, "first_party_modules", lambda: {"a": None, "b": None, "c": None})
    graph = {"a": {"b"}, "b": {"a"}, "c": set()}
    monkeypatch.setattr(check_cold_imports, "build_graph", lambda _modules, *_, **__: graph)
    monkeypatch.setattr(check_cold_imports, "LAYER_CONTRACTS", ())

    check_cold_imports.write_baseline({"a", "b"})
    assert check_cold_imports.main(["--static-only"]) == 0

    graph["c"] = {"a"}
    graph["b"] = {"c"}
    assert check_cold_imports.main(["--static-only"]) == 1
    assert "new: c" in capsys.readouterr().out

    graph.update({"a": set(), "b": set(), "c": set()})
    assert check_cold_imports.main(["--static-only", "--update"]) == 0
    assert check_cold_imports.load_baseline() == set()


_WORKER = _SCRIPT.parent / "cold_import_worker.py"


def _write(root: Path, files: dict[str, str]) -> Path:
    for relative, source in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source))
    return root


def _run_worker(checkout: Path, modules: list[str], *, prelude: str = "") -> dict[str, str | None]:
    """Run the worker as CI does (``python -I``); ``prelude`` runs first, as a ``.pth`` file in site-packages would."""
    command = [sys.executable, "-I", str(_WORKER), str(checkout)]
    if prelude:
        run_worker = f"import runpy, sys\nsys.argv = {command[2:]!r}\nrunpy.run_path(sys.argv[0], run_name='__main__')"
        bootstrap = f"{prelude}\n{run_worker}"
        command = [sys.executable, "-I", "-c", bootstrap]
    env = {**os.environ, "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"}
    result = subprocess.run(
        command, input=json.dumps({"modules": modules, "jobs": 2}), capture_output=True, text=True, env=env, check=False
    )
    records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert result.returncode == 0, result.stderr
    return {record["module"]: record["error"] for record in records if "module" in record}


def test_each_module_is_imported_with_no_first_party_module_loaded(tmp_path) -> None:
    # a imports b, b imports a name from a: entering at b works, entering at a fails. A shared interpreter that
    # imported b first would hide the failure; the worker must not.
    checkout = _write(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/a.py": "import pkg.b\nVALUE = 1\n",
            "pkg/b.py": "from pkg.a import VALUE\n",
        },
    )

    outcomes = _run_worker(checkout, ["pkg.b", "pkg.a", "pkg.b"])

    assert outcomes["pkg.b"] is None
    assert "partially initialized module 'pkg.a'" in (outcomes["pkg.a"] or "")


def test_a_module_that_kills_its_process_is_reported_and_the_others_still_run(tmp_path) -> None:
    checkout = _write(
        tmp_path,
        {
            "dies.py": "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n",
            "leaves.py": "import os\nos._exit(3)\n",
            "fine.py": "",
        },
    )

    outcomes = _run_worker(checkout, ["dies", "leaves", "fine"])

    assert outcomes == {"dies": "killed by signal 9", "leaves": "exited with status 3", "fine": None}


def test_cold_import_uses_the_checkout_not_site_packages(tmp_path) -> None:
    checkout = _write(tmp_path, {"only_in_checkout.py": "VALUE = 1\n"})

    outcomes = _run_worker(checkout, ["only_in_checkout", "pytest"])

    assert outcomes["only_in_checkout"] is None
    # A module that only exists in site-packages must fail, not pass from another tree.
    assert "outside the checkout" in (outcomes["pytest"] or "")


_FAKE_EDITABLE_FINDER = """
import importlib.abc, importlib.util, sys
from pathlib import Path
OTHER = Path({other!r})
class _EditableFinder(importlib.abc.MetaPathFinder):
    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        top, _, rest = fullname.partition(".")
        if top != "shadow":
            return None
        if not rest:
            return importlib.util.spec_from_file_location(
                fullname, OTHER / "shadow" / "__init__.py", submodule_search_locations=[str(OTHER / "shadow")]
            )
        return importlib.util.spec_from_file_location(fullname, OTHER / "shadow" / f"{{rest}}.py")
"""


def test_an_editable_install_of_another_tree_never_supplies_a_module(tmp_path) -> None:
    """setuptools' ``__editable__`` finder survives ``-I`` and PYTHONPATH pinning; the worker must strip it."""
    checkout = _write(tmp_path / "checkout", {"shadow/__init__.py": "WHERE = 'checkout'\n"})
    other = _write(tmp_path / "other", {"shadow/__init__.py": "WHERE = 'other'\n", "shadow/extra.py": ""})
    finder_dir = _write(
        tmp_path / "site", {"__editable___shadow_finder.py": _FAKE_EDITABLE_FINDER.format(other=str(other))}
    )
    # Worst case: the finder sits ahead of the path finder, as an editable install can.
    prelude = (
        f"import sys; sys.path.insert(0, {str(finder_dir)!r})\n"
        "import __editable___shadow_finder as f; sys.meta_path.insert(0, f._EditableFinder)"
    )
    control = subprocess.run(
        [sys.executable, "-I", "-c", f"{prelude}\nimport shadow.extra, shadow; print(shadow.WHERE)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert control.stdout.strip() == "other"  # the fixture really shadows the checkout without the worker

    outcomes = _run_worker(checkout, ["shadow", "shadow.extra"], prelude=prelude)

    assert outcomes["shadow"] is None
    assert "No module named 'shadow.extra'" in (outcomes["shadow.extra"] or "")


def test_files_a_module_execs_at_import_time_are_its_edges(monkeypatch, tmp_path) -> None:
    root = _write(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/loader.py": "",
            "pkg/tool.py": "import pkg.loader\n",
            "pkg/dynamic/real/PROMPT.py": "import pkg.tool\n",
            "pkg/dynamic/_template/PROMPT.py": "import pkg.never\n",
            "elsewhere/dynamic/outside/PROMPT.py": "import pkg.tool\n",
        },
    )
    monkeypatch.setattr(
        check_cold_imports,
        "DYNAMIC_IMPORTERS",
        {"pkg.loader": ("pkg/dynamic/*/PROMPT.py", "elsewhere/dynamic/*/PROMPT.py")},
    )
    modules = {
        "pkg": root / "pkg/__init__.py",
        "pkg.loader": root / "pkg/loader.py",
        "pkg.tool": root / "pkg/tool.py",
        "pkg.never": root / "pkg/__init__.py",
        "pkg.dynamic.real.PROMPT": root / "pkg/dynamic/real/PROMPT.py",
    }

    graph = check_cold_imports.build_graph(modules, root)

    # The scanned PROMPT.py is an edge; the unscanned one contributes its imports; _template is skipped.
    assert graph["pkg.loader"] == {"pkg.dynamic.real.PROMPT", "pkg", "pkg.tool"}
    assert ["pkg.dynamic.real.PROMPT", "pkg.loader", "pkg.tool"] in check_cold_imports.cycles(graph)


def test_strip_editable_installs_removes_finders_hooks(monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("cold_import_worker", _WORKER)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    finder = type("_EditableFinder", (), {"__module__": "__editable___pkg_finder"})

    def hook(path):
        raise ImportError(path)

    hook.__module__ = "__editable___pkg_finder"
    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, finder])
    monkeypatch.setattr(sys, "path_hooks", [*sys.path_hooks, hook])

    removed = worker.strip_editable_installs()

    assert finder not in sys.meta_path
    assert hook not in sys.path_hooks
    assert "meta_path:__editable___pkg_finder" in removed
    assert "path_hook:__editable___pkg_finder" in removed


def test_host_run_modules_are_exact_patterns_with_reasons() -> None:
    for pattern, reason in check_cold_imports.HOST_RUN_MODULES.items():
        assert reason.strip(), pattern
        assert any(check_cold_imports.is_host_run(name) for name in check_cold_imports.first_party_modules()), pattern
    assert check_cold_imports.is_host_run("agentflow_core.bundled.connection_providers.github.tools")
    assert not check_cold_imports.is_host_run("agentflow_core.bundled.connection_providers.github.provider")


def test_shards_partition_the_targets(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(check_cold_imports, "BASELINE_PATH", tmp_path / "import_cycles.json")
    names = [f"m{index}" for index in range(7)]
    monkeypatch.setattr(check_cold_imports, "first_party_modules", lambda: dict.fromkeys(names))
    monkeypatch.setattr(check_cold_imports, "build_graph", lambda _modules, *_, **__: {name: set() for name in names})
    monkeypatch.setattr(check_cold_imports, "LAYER_CONTRACTS", ())
    seen: list[str] = []

    def fake_cold_import_all(_worker, targets, _jobs):
        seen.extend(targets)
        return dict.fromkeys(targets)

    monkeypatch.setattr(check_cold_imports, "start_worker", object)
    monkeypatch.setattr(check_cold_imports, "cold_import_all", fake_cold_import_all)
    for shard in ("1/3", "2/3", "3/3"):
        assert check_cold_imports.main(["--shard", shard]) == 0

    assert sorted(seen) == sorted(names)
    assert len(seen) == len(set(seen))


_CONTRACT = check_cold_imports.LayerContract(
    name="engine loads no content",
    sources=("framework", "app"),
    forbidden=("agents", "prompts"),
    exceptions={"agentflow_core.adapter": "composes the bundled distribution"},
)


def test_layer_contract_follows_import_time_chains_and_names_the_offending_import() -> None:
    graph = {
        "agentflow_core.app.routes": {"agentflow_core.service"},
        "agentflow_core.service": {"agentflow_core.leaf"},
        "agentflow_core.leaf": {"agents"},  # e.g. `import agents.main_agent` hoisted to module level
        "agentflow_core.lazy": set(),  # imports agents inside a function body: no import-time edge
        "agentflow_core.adapter": {"prompts"},
        "agents": {"agentflow_core.leaf"},
        "tools.anything": {"agents"},  # not a source layer
    }

    chains, stale = check_cold_imports.contract_violations(graph, _CONTRACT)

    assert chains == [
        ["agentflow_core.app.routes", "agentflow_core.service", "agentflow_core.leaf", "agents"],
        ["agentflow_core.leaf", "agents"],
        ["agentflow_core.service", "agentflow_core.leaf", "agents"],
    ]
    assert stale == []


def test_layer_contract_exception_covers_only_its_own_module_and_goes_stale() -> None:
    through_adapter = {"agentflow_core.adapter": {"prompts"}, "app.main": {"agentflow_core.adapter"}}
    chains, stale = check_cold_imports.contract_violations(through_adapter, _CONTRACT)
    assert chains == [["app.main", "agentflow_core.adapter", "prompts"]]
    assert stale == []

    chains, stale = check_cold_imports.contract_violations({"agentflow_core.adapter": set()}, _CONTRACT)
    assert chains == []
    assert stale == ["agentflow_core.adapter"]


def test_layer_contracts_see_unscanned_content_packages_but_not_content_gated_discovery(monkeypatch, tmp_path) -> None:
    root = _write(
        tmp_path,
        {
            "agentflow_core/__init__.py": "",
            "agentflow_core/hoisted.py": "from migrations.versions import head\n",
            "agentflow_core/loader.py": "",
            "agentflow_core/clean.py": "def f():\n    import agents.main_agent\n",
            "agentflow_core/bundled/prompts/dynamic/role/PROMPT.py": "import agents.main_agent\n",
        },
    )
    monkeypatch.setattr(
        check_cold_imports,
        "DYNAMIC_IMPORTERS",
        {"agentflow_core.loader": ("agentflow_core/bundled/prompts/dynamic/*/PROMPT.py",)},
    )
    monkeypatch.setattr(
        check_cold_imports, "CONTENT_GATED_PATTERNS", frozenset({"agentflow_core/bundled/prompts/dynamic/*/PROMPT.py"})
    )
    modules = {
        name: root / f"{name.replace('.', '/')}.py" for name in ("agentflow_core.hoisted", "agentflow_core.loader")
    }
    modules["agentflow_core.clean"] = root / "agentflow_core/clean.py"
    keep = frozenset({"agents", "migrations"})

    contract_graph = check_cold_imports.build_graph(modules, root, include_gated=False, keep_tops=keep)
    assert contract_graph["agentflow_core.hoisted"] == {"migrations"}
    assert contract_graph["agentflow_core.loader"] == set()
    assert contract_graph["agentflow_core.clean"] == set()

    # Cycle detection still follows gated discovery; the contract graph alone ignores it.
    assert check_cold_imports.build_graph(modules, root, keep_tops=keep)["agentflow_core.loader"] == {"agents"}


def test_checked_in_layer_contracts_hold_on_this_tree() -> None:
    modules = check_cold_imports.first_party_modules()
    forbidden = frozenset(top for contract in check_cold_imports.LAYER_CONTRACTS for top in contract.forbidden)
    graph = check_cold_imports.build_graph(modules, include_gated=False, keep_tops=forbidden)
    for contract in check_cold_imports.LAYER_CONTRACTS:
        assert all(reason.strip() for reason in contract.exceptions.values())
        assert check_cold_imports.contract_violations(graph, contract) == ([], [])


def test_a_broken_layer_contract_fails_the_static_gate(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(check_cold_imports, "BASELINE_PATH", tmp_path / "import_cycles.json")
    monkeypatch.setattr(check_cold_imports, "first_party_modules", lambda: {"agentflow_core.x": None, "app.y": None})
    graph = {"agentflow_core.x": {"agents"}, "app.y": {"agentflow_core.x"}}
    monkeypatch.setattr(check_cold_imports, "build_graph", lambda _modules, *_, **__: graph)
    monkeypatch.setattr(check_cold_imports, "LAYER_CONTRACTS", (_CONTRACT,))
    check_cold_imports.write_baseline(set())

    assert check_cold_imports.main(["--static-only"]) == 1
    out = capsys.readouterr().out
    assert (
        "agentflow_core.x imports agents at import time, so 2 module(s) load it, e.g. agentflow_core.x -> agents" in out
    )
    assert "Stale layer-contract exception (engine loads no content): agentflow_core.adapter" in out


def test_packages_that_start_native_threads_are_never_preloaded_in_the_fork_parent() -> None:
    """The worker forks per module; a preloaded ddtrace runtime thread can deadlock os.fork() (macOS atfork + mDNS)."""
    spec = importlib.util.spec_from_file_location("cold_import_worker", _WORKER)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    names = ["sqlalchemy", "ddtrace", "ddtrace.internal.native", "ddtrace_extra", "litellm"]

    assert worker.fork_safe_preloads(names) == ["sqlalchemy", "ddtrace_extra", "litellm"]
