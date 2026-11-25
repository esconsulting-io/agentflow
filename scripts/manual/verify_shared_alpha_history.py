"""Verify the frozen historical migration review without executing either migration variant."""

import ast
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[2]


def _blob(source: str, path: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(ROOT), "show", f"{source}:{path}"])


def _body(data: bytes, *, documentation: bool = False) -> str:
    tree = ast.parse(data)
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "backward_compatible" for target in node.targets)
        )
    ]
    if documentation:
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if (
                isinstance(body, list)
                and body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body.pop(0)
    return ast.dump(tree)


def main() -> None:
    manifest = json.loads((ROOT / "migrations/historical-reconciliation.json").read_text())
    baselines = json.loads((ROOT / "docs/operations/shared-alpha-baselines.json").read_text())
    honeycomb, syncly = baselines["consumers"]
    assert manifest["source_sha"] == honeycomb["source_sha"]
    assert manifest["canonical_sha"] == syncly["legacy_branch_sha"]
    entries = manifest["entries"]
    expected = {entry["path"] for entry in baselines["preexisting_common_migration_byte_differences"]}
    assert len(entries) == len(expected) and {entry["path"] for entry in entries} == expected
    data = (ROOT / manifest["archive"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == manifest["archive_sha256"]
    reviewed_executable_changes = {
        "0131_prompt_builder_authoring.py": "lazy-validation-import",
        "0161_add_agentflow_helper_models.py": "forward-default-transition",
        "0187_retire_atscale_demo_artifact.py": "error-wording",
        "0245_conversation_topics.py": "forward-default-transition",
    }
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert len(archive.infolist()) == len(entries) and set(archive.namelist()) == expected
        for entry in entries:
            path = entry["path"]
            original = _blob(manifest["source_sha"], path)
            canonical = _blob(manifest["canonical_sha"], path)
            assert archive.read(path) == original
            assert (ROOT / path).read_bytes() == canonical
            assert hashlib.sha256(original).hexdigest() == entry["source_sha256"]
            assert hashlib.sha256(canonical).hexdigest() == entry["canonical_sha256"]
            if _body(original) == _body(canonical):
                classification = "maintenance-metadata"
            elif _body(original, documentation=True) == _body(canonical, documentation=True):
                classification = "documentation"
            else:
                classification = reviewed_executable_changes[Path(path).name]
            assert entry["classification"] == classification and entry["review"]
    print(
        json.dumps(
            {
                "status": "verified",
                "files": len(entries),
                "classifications": Counter(entry["classification"] for entry in entries),
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
