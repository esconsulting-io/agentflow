"""Build a tagged Core release from a clean Git archive without changing the checkout.

Every channel builds here (docs/releasing.md, 2.1): alphas `X.Y.ZaN` keep manifest v1 exactly as consumers read it
today; dev builds `X.Y.Z.devN`, release candidates `X.Y.ZrcN` and stable `X.Y.Z` write manifest v2, which adds the
sdist, the channel and source branch, and the release evidence recorded by Release cut (rehearsal, e2e, promotion).
"""

import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from zipfile import ZipFile

REPOSITORY = Path(__file__).resolve().parents[1]
_NUMBER = r"(?:0|[1-9][0-9]*)"
RELEASE_TAG = re.compile(rf"v(?P<base>{_NUMBER}\.{_NUMBER}\.{_NUMBER})(?:(?P<kind>a|rc|\.dev)[1-9][0-9]*)?")
SOURCE_REF = re.compile(rf"refs/heads/(?:main|release/{_NUMBER}\.{_NUMBER})")
EVIDENCE = "release-evidence.json"


def release_version(tag: str) -> str:
    if not RELEASE_TAG.fullmatch(tag):
        raise ValueError(
            "Expected a release tag such as v0.3.0a1, v0.4.0.dev1, v0.3.0rc1 or v0.3.0; "
            "use a new number for every candidate"
        )
    return tag[1:]


def release_base(tag: str) -> str:
    release_version(tag)
    match = RELEASE_TAG.fullmatch(tag)
    assert match is not None
    return match["base"]


def release_channel(tag: str) -> str:
    """`alpha` (aN and .devN), `rc` or `stable`."""
    release_version(tag)
    match = RELEASE_TAG.fullmatch(tag)
    assert match is not None
    return {"rc": "rc", None: "stable"}.get(match["kind"], "alpha")


def manifest_schema(tag: str) -> int:
    """Alphas keep the v1 manifest consumers parse today; every other form is v2."""
    match = RELEASE_TAG.fullmatch(tag)
    return 1 if match is not None and match["kind"] == "a" else 2


# Stage 1 names, kept for callers and tests.
alpha_version = release_version
alpha_base = release_base


def verify_shared_head(source_sha: str, source_ref: str = "refs/heads/main") -> None:
    """Refuse publication of a feature, legacy, or superseded commit: alphas and dev builds ship only the head."""
    head = json.loads(
        subprocess.check_output(
            ["gh", "api", f"repos/esconsulting-io/agentflow/git/ref/{source_ref.removeprefix('refs/')}"], text=True
        )
    )["object"]["sha"]
    if head != source_sha:
        name = source_ref.removeprefix("refs/heads/")
        raise ValueError(f"Publish only the current {name} head: expected {head}, selected {source_sha}")


def verify_on_branch(source_sha: str, source_ref: str) -> None:
    """An rc or stable ships a commit that is on its branch; the branch may have moved on during rehearsal."""
    branch = source_ref.removeprefix("refs/heads/")
    status = json.loads(
        subprocess.check_output(
            ["gh", "api", f"repos/esconsulting-io/agentflow/compare/{source_sha}...{branch}"], text=True
        )
    )["status"]
    if status not in ("ahead", "identical"):
        raise ValueError(f"{source_sha} is not on {branch} (compare status {status})")


def verify_source(tag: str, source_sha: str, source_ref: str) -> None:
    if not SOURCE_REF.fullmatch(source_ref):
        raise ValueError(f"Releases come from main or a release/X.Y branch, not {source_ref}")
    if release_channel(tag) == "alpha":
        if source_ref != "refs/heads/main":
            raise ValueError("Alphas and dev builds come from main")
        verify_shared_head(source_sha)
    else:
        verify_on_branch(source_sha, source_ref)


def _distribution_metadata(wheel: Path) -> dict[str, str]:
    with ZipFile(wheel) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("Expected one wheel distribution")
        metadata = BytesParser().parsebytes(archive.read(names[0]))
    return {"Name": metadata["Name"], "Version": metadata["Version"]}


def write_release_manifest(
    output: Path,
    *,
    tag: str,
    source_sha: str,
    shared_head_sha: str | None = None,
    source_ref: str | None = None,
) -> None:
    if shared_head_sha is not None and shared_head_sha != source_sha:
        raise ValueError("Shared alpha provenance must identify the exact source commit")
    version = release_version(tag)
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one core wheel")
    metadata = _distribution_metadata(wheels[0])
    if metadata["Name"] != "agentflow-backend" or metadata["Version"] != version:
        raise ValueError("Wheel identity must match the release tag")
    schema = manifest_schema(tag)
    files = [wheels[0], output / "core-requirements.txt"]
    manifest: dict[str, object] = {
        "schema_version": schema,
        "repository": "esconsulting-io/agentflow",
        "tag": tag,
        "version": version,
        "source_sha": source_sha,
    }
    if schema == 2:
        sdists = list(output.glob("*.tar.gz"))
        if [path.name for path in sdists] != [f"agentflow_backend-{version}.tar.gz"]:
            raise ValueError("Expected exactly one sdist named for the release version")
        files.append(sdists[0])
        evidence_path = output / EVIDENCE
        evidence = json.loads(evidence_path.read_text()) if evidence_path.exists() else {}
        if evidence:
            files.append(evidence_path)
        manifest["channel"] = release_channel(tag)
        manifest["source_ref"] = source_ref or "refs/heads/main"
        manifest["evidence"] = evidence
    manifest["files"] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    if schema == 1 and shared_head_sha is not None:
        manifest["source_ref"] = "refs/heads/main"
        manifest["shared_head_sha"] = shared_head_sha
    (output / "core-release.json").write_text(json.dumps(manifest, indent=2) + "\n")


def build(
    tag: str,
    commit: str,
    output: Path,
    *,
    shared_release: bool = False,
    source_ref: str = "refs/heads/main",
    evidence: Path | None = None,
) -> None:
    source_sha = resolve_commit(commit)
    if shared_release:
        verify_source(tag, source_sha, source_ref)
    build_wheel(
        release_version(tag),
        base=release_base(tag),
        source_sha=source_sha,
        output=output,
        sdist=manifest_schema(tag) == 2,
    )
    if shared_release:
        verify_source(tag, source_sha, source_ref)
    if evidence is not None:
        if manifest_schema(tag) == 1:
            raise ValueError("Alpha manifests stay v1 and carry no evidence")
        shutil.copyfile(evidence, output.resolve() / EVIDENCE)
    write_release_manifest(
        output.resolve(),
        tag=tag,
        source_sha=source_sha,
        shared_head_sha=source_sha if shared_release else None,
        source_ref=source_ref,
    )


def resolve_commit(commit: str) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=REPOSITORY, text=True
    ).strip()


def build_wheel(version: str, *, base: str, source_sha: str, output: Path, sdist: bool = False) -> None:
    """Build the wheel (and for v2 the sdist) and the dependency snapshot from a clean archive of `source_sha`."""
    repository = REPOSITORY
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
                "--extra",
                "brand",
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
        if old_version != base:
            raise ValueError(
                f"Version {version} does not match pyproject.toml version {old_version}; "
                "bump pyproject.toml in a PR before cutting a new base version"
            )
        original = original.replace(f'version = "{old_version}"', f'version = "{version}"', 1)
        if tomllib.loads(original)["project"]["version"] != version:
            raise ValueError("Could not set the build version")
        manifest_path.write_text(original)
        kinds = ["--sdist", "--wheel"] if sdist else ["--wheel"]
        subprocess.run(["uv", "build", *kinds, "--out-dir", str(output)], cwd=source, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--shared-release", action="store_true", help="Verify the live source branch and record its provenance"
    )
    parser.add_argument("--source-ref", default="refs/heads/main", help="main or release/X.Y")
    parser.add_argument("--evidence", type=Path, help="v2 only: release-evidence.json from Release cut")
    args = parser.parse_args()
    build(
        args.tag,
        args.commit,
        args.output,
        shared_release=args.shared_release,
        source_ref=args.source_ref,
        evidence=args.evidence,
    )
