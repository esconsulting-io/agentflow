"""LAYER-2 cold-import gate: static import-time graph, cycle detection and the shrink-only baseline."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import textwrap

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_cold_imports.py"
_spec = importlib.util.spec_from_file_location("check_cold_imports", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_cold_imports = importlib.util.module_from_spec(_spec)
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
    monkeypatch.setattr(check_cold_imports, "build_graph", lambda _modules: graph)

    check_cold_imports.write_baseline({"a", "b"})
    assert check_cold_imports.main(["--static-only"]) == 0

    graph["c"] = {"a"}
    graph["b"] = {"c"}
    assert check_cold_imports.main(["--static-only"]) == 1
    assert "new: c" in capsys.readouterr().out

    graph.update({"a": set(), "b": set(), "c": set()})
    assert check_cold_imports.main(["--static-only", "--update"]) == 0
    assert check_cold_imports.load_baseline() == set()


def test_cold_import_uses_the_checkout_not_site_packages(monkeypatch, tmp_path) -> None:
    (tmp_path / "only_in_checkout.py").write_text("VALUE = 1\n")
    monkeypatch.setattr(check_cold_imports, "_ROOT", tmp_path)

    assert check_cold_imports.cold_import("only_in_checkout") is None
    # A module that only exists in site-packages must fail, not pass from another tree.
    error = check_cold_imports.cold_import("pytest")
    assert error is not None
    assert "outside the checkout" in error
