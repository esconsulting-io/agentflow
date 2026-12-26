"""The shipped default and explicit supported-loader compositions expose the same capabilities."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_first_party_contributions_load_independently_without_changing_default_manifests():
    root = Path(__file__).resolve().parents[3]
    results = []
    for mode in ("default", "isolated", "overlap"):
        process = subprocess.run(
            [sys.executable, "-m", "tests.fixtures.first_party_contribution_probe", mode],
            cwd=root,
            env={
                **os.environ,
                "AGENTFLOW_EXTENSION_MODULES": "",
                "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED": "false",
                "AGENTFLOW_DEFAULT_CONTENT_ENABLED": "true",
                "AGENTFLOW_FIRST_PARTY_MODULES": ""
                if mode == "isolated"
                else "agentflow_core.first_party.brand,agentflow_core.first_party.model_council",
            },
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert process.returncode == 0, process.stderr
        results.append(json.loads(process.stdout.splitlines()[-1]))
    default, isolated, overlap = results
    assert default.pop("extensions") == ["agentflow-brand", "agentflow-model-council"]
    assert isolated.pop("extensions") == ["agentflow-brand", "agentflow-model-council"]
    assert overlap.pop("extensions") == ["agentflow-brand", "agentflow-model-council"]
    assert isolated == overlap == default


@pytest.mark.parametrize("kind", ["artifacts", "skills"])
def test_relocated_content_ignores_only_bytecode_residue_and_still_refuses_malformed_definitions(tmp_path, kind):
    from agentflow_core.artifacts.defaults import load_artifact_defaults
    from agentflow_core.skills.defaults import scan_skill_root

    scan = (lambda: load_artifact_defaults(root=tmp_path)) if kind == "artifacts" else lambda: scan_skill_root(tmp_path)
    cache = tmp_path / "moved_feature" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "ARTIFACT.cpython-311.pyc").write_bytes(b"bytecode residue")
    assert all(item.name != "moved_feature" for item in scan())
    (cache / "unexpected.txt").write_text("A real malformed definition must still fail")
    with pytest.raises(ValueError, match="Missing (ARTIFACT.py|SKILL.md)"):
        scan()
