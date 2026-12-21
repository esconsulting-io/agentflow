"""Check the actual wheel before installation, including all package data."""

from pathlib import Path
import sys
from zipfile import ZipFile

# Shrink only. ES-1223 removes migrations, ES-1224 empties this set (step 2).
# ES-1229 removes the placeholders too, leaving only agentflow_core (step 4).
UNMOVED = {
    "app",
    "artifacts",
    "config",
    "content_packs",
    "eval_datasets",
    "eval_environments",
    "framework",
    "knowledge_bases",
    "main.py",
    "migrations",
    "prompts",
    "sandbox",
    "scripts",
    "skills",
    "tools",
}
PLACEHOLDERS = {"agents", "connection_providers"}


def check(wheel: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    with ZipFile(wheel) as archive:
        files = set(archive.namelist())
    metadata = wheel.name.split("-")
    expected = UNMOVED | PLACEHOLDERS | {"agentflow_core", f"{metadata[0]}-{metadata[1]}.dist-info"}
    actual = {path.partition("/")[0] for path in files}
    assert actual == expected, (actual - expected, expected - actual)
    for name in PLACEHOLDERS:
        assert {path for path in files if path.startswith(name + "/")} == {f"{name}/__init__.py"}
        assert {p.name for p in (root / name).iterdir() if p.name != "__pycache__"} == {"__init__.py"}
        package = root / "agentflow_core" / "bundled" / name
        sources = {path.relative_to(root).as_posix() for path in package.rglob("*.py")}
        assert len(sources) > 1 and sources <= files, (name, sources - files)


if __name__ == "__main__":
    check(Path(sys.argv[1]))
