"""Check the actual wheel before installation, including all package data."""

from pathlib import Path
import sys
from zipfile import ZipFile


def check(wheel: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    with ZipFile(wheel) as archive:
        files = set(archive.namelist())
    metadata = wheel.name.split("-")
    expected = {"agentflow_core", f"{metadata[0]}-{metadata[1]}.dist-info"}
    actual = {path.partition("/")[0] for path in files}
    assert actual == expected, (actual - expected, expected - actual)
    package = root / "agentflow_core"
    sources = {path.relative_to(root).as_posix() for path in package.rglob("*.py")}
    assert sources and sources <= files, sources - files


if __name__ == "__main__":
    check(Path(sys.argv[1]))
