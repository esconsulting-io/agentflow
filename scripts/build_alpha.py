"""Build a tagged core alpha from a clean Git archive without changing the checkout."""

import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib
from zipfile import ZipFile


def alpha_version(tag: str) -> str:
    if not re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)a[1-9][0-9]*", tag):
        raise ValueError("Expected an alpha tag such as v0.3.0a1; use a new number for every candidate")
    return tag[1:]


def write_release_manifest(output: Path, *, tag: str, source_sha: str) -> None:
    version = alpha_version(tag)
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one core wheel")
    with ZipFile(wheels[0]) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("Expected one wheel distribution")
        metadata = BytesParser().parsebytes(archive.read(names[0]))
    if metadata["Name"] != "agentflow-backend" or metadata["Version"] != version:
        raise ValueError("Wheel identity must match the alpha tag")
    files = [wheels[0], output / "core-requirements.txt"]
    manifest = {
        "schema_version": 1,
        "repository": "esconsulting-io/agentflow",
        "tag": tag,
        "version": version,
        "source_sha": source_sha,
        "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files},
    }
    (output / "core-release.json").write_text(json.dumps(manifest, indent=2) + "\n")


def build(tag: str, commit: str, output: Path) -> None:
    version = alpha_version(tag)
    repository = Path(__file__).resolve().parents[1]
    source_sha = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=repository, text=True
    ).strip()
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("The release output directory must be empty; existing artifacts are never replaced")
    with tempfile.TemporaryDirectory(prefix="agentflow-alpha-") as temporary:
        root = Path(temporary)
        archive_path = root / "source.tar"
        subprocess.run(["git", "archive", "--output", str(archive_path), source_sha], cwd=repository, check=True)
        source = root / "source"
        source.mkdir()
        with tarfile.open(archive_path) as archive:
            archive.extractall(source, filter="data")
        # Export the tagged commit's lock before changing only its build version.
        subprocess.run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-hashes",
                "--output-file",
                str(output / "core-requirements.txt"),
            ],
            cwd=source,
            check=True,
        )
        manifest_path = source / "pyproject.toml"
        original = manifest_path.read_text()
        old_version = tomllib.loads(original)["project"]["version"]
        original = original.replace(f'version = "{old_version}"', f'version = "{version}"', 1)
        if tomllib.loads(original)["project"]["version"] != version:
            raise ValueError("Could not set the alpha build version")
        manifest_path.write_text(original)
        subprocess.run(["uv", "build", "--wheel", "--out-dir", str(output)], cwd=source, check=True)
    write_release_manifest(output, tag=tag, source_sha=source_sha)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.tag, args.commit, args.output)
