"""Check the actual wheel before installation, including all package data."""

from pathlib import Path
import sys
from zipfile import ZipFile

# Shrink only. ES-1224 empties this set (step 2).
# ES-1229 removes the placeholders too, leaving only agentflow_core (step 4).
UNMOVED: set[str] = set()
PLACEHOLDERS = {
    "agents",
    "connection_providers",
    "app",
    "config",
    "framework",
    "tools",
    "artifacts",
    "prompts",
    "content_packs",
}


def check(wheel: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    with ZipFile(wheel) as archive:
        files = set(archive.namelist())
    metadata = wheel.name.split("-")
    # These non-importable renderer assets install under the environment's share directory.
    data = f"{metadata[0]}-{metadata[1]}.data"
    worker = {
        "presentation-engine/package.json",
        "presentation-engine/package-lock.json",
        "presentation-engine/run.mjs",
        "presentation-engine/tabler-icons.svg",
        "presentation-engine/TABLER-LICENSE.txt",
        "web/patches/@openpresentation__opf-pptx@0.40.0.patch",
    }
    expected_assets = {f"{data}/data/share/agentflow/{path}" for path in worker}
    assert {path for path in files if path.startswith(f"{data}/")} == expected_assets
    expected = (
        UNMOVED
        | PLACEHOLDERS
        | {data, "agentflow_core", "main.py", "scripts", f"{metadata[0]}-{metadata[1]}.dist-info"}
    )
    actual = {path.partition("/")[0] for path in files}
    assert actual == expected, (actual - expected, expected - actual)
    package = root / "agentflow_core"
    launchers = {"scripts/" + path.name for path in (package / "scripts").glob("*.py")}
    assert {path for path in files if path.startswith("scripts/")} == launchers
    for name in PLACEHOLDERS:
        allowed = {"__init__.py"}
        if name == "config":
            allowed.add("uvicorn_logging.json")
        assert {path for path in files if path.startswith(name + "/")} == {f"{name}/{file}" for file in allowed}
        assert {p.name for p in (root / name).iterdir() if p.name != "__pycache__"} == allowed
    assert "agentflow_core/app/mcp_server/inbox/card.html" in files
    sources = {path.relative_to(root).as_posix() for path in package.rglob("*.py")}
    assert sources and sources <= files, sources - files


if __name__ == "__main__":
    check(Path(sys.argv[1]))
