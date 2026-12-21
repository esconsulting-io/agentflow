from pathlib import Path
import shutil

from scripts import check_startup_imports as startup

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def _write(root: Path, rel: str, body: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _checkout(root: Path, *, tool_module: str) -> Path:
    """A checkout whose startup entry points match the real ones; tool discovery imports ``tool_module``."""
    _write(root, "scripts/__init__.py")
    shutil.copy(_REPOSITORY_ROOT / "scripts" / "cold_import_worker.py", root / "scripts" / "cold_import_worker.py")
    shutil.copy(startup.__file__, root / "scripts" / "check_startup_imports.py")
    _write(root, "agents/__init__.py", "def register_agent_implementations():\n    pass\n")
    for package in ("artifacts", "extensions", "observability", "tools"):
        _write(root, f"framework/{package}/__init__.py")
    _write(root, "framework/__init__.py")
    _write(root, "tools/__init__.py")
    _write(root, "framework/observability/enhanced_logger.py", "from logging import getLogger as get_logger\n")
    _write(root, "framework/artifacts/defaults.py", "def load_artifact_defaults():\n    pass\n")
    _write(root, "framework/extensions/loader.py", "def load_configured_extensions():\n    pass\n")
    _write(root, "framework/tools/discovery.py", "def import_tool_modules():\n    from tools import forecast\n")
    _write(root, "tools/forecast.py", tool_module)
    return root


def test_startup_loading_a_lazy_package_fails_with_its_import_chain(tmp_path: Path) -> None:
    root = _checkout(tmp_path, tool_module="import idna\n")

    found = startup.startup_imports(root)
    messages = startup.problems(found, {"lazy": {"idna": "loads when a host name is encoded"}, "allowed": []})

    assert messages == [
        "startup imports idna, which must load lazily: loads when a host name is encoded. First-party import chain:\n"
        "    framework/tools/discovery.py:2\n"
        "    tools/forecast.py:1"
    ]


def test_startup_holds_when_the_package_loads_only_where_the_feature_runs(tmp_path: Path) -> None:
    root = _checkout(tmp_path, tool_module="def encode(name):\n    import idna\n\n    return idna.encode(name)\n")

    found = startup.startup_imports(root)

    assert "idna" not in found["third_party"]
    assert startup.problems(found, {"lazy": {"idna": "loads when a host name is encoded"}, "allowed": []}) == []


def test_startup_package_outside_the_allowed_budget_fails(tmp_path: Path) -> None:
    root = _checkout(tmp_path, tool_module="import idna\n")
    found = startup.startup_imports(root)

    assert startup.problems(found, {"lazy": {}, "allowed": ["idna"]}) == []
    assert startup.problems(found, {"lazy": {}, "allowed": []})[0].startswith(
        "startup imports idna, which is not in the startup budget."
    )
