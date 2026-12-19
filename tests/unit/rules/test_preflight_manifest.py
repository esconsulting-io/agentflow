"""Exercise the lint command on small workflow and manifest pairs."""

import json
from pathlib import Path

import pytest

from scripts.check_preflight_manifest import main


@pytest.fixture
def manifest_repo(tmp_path: Path) -> Path:
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci/checks.toml").write_text(
        """
[[setup]]
workflow = "ci.yml"
ci_job = "lint"
ci_step = "prepare"

[[checks]]
workflow = "ci.yml"
ci_job = "lint"
ci_step = "Scan"
command = 'scan "$BASE" ${{ matrix.part }}'

[[checks]]
workflow = "ci.yml"
ci_job = "build"
ci_step = "./.github/actions/build"
action_step = "Verify"
ci_setup = "install tools"
command = "verify --strict"
"""
    )
    (tmp_path / ".github/workflows").mkdir(parents=True)
    action = tmp_path / ".github/actions/build"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        """runs:
  using: composite
  steps:
    - name: Verify
      shell: bash
      run: |
        install tools
        verify --strict
"""
    )
    (tmp_path / ".github/workflows/ci.yml").write_text(
        r"""on: [pull_request, push]
jobs:
  lint:
    steps:
      - id: prepare
        run: install
      - name: Scan
        run: |
          scan   "${BASE}" \
            ${{ matrix.part }}
  build:
    steps:
      - uses: ./.github/actions/build
"""
    )
    return tmp_path


def test_accepts_setup_and_equivalent_shell_expansions(manifest_repo, capsys):
    assert main(manifest_repo, ("ci.yml",)) == 0
    assert capsys.readouterr().out == "Preflight manifest matches 2 checks. 0 missing steps.\n"


def test_reports_all_missing_stale_and_changed_steps(manifest_repo, capsys):
    (manifest_repo / ".github/workflows/ci.yml").write_text(
        """on: pull_request
jobs:
  lint:
    steps:
      - name: Scan
        run: scan "$BASE" ${{ matrix.other }}
      - run: check new-file
      - uses: ./.github/actions/new-check
  other:
    steps:
      - id: prepare
        run: check something
"""
    )
    assert main(manifest_repo, ("ci.yml",)) == 1
    assert set(capsys.readouterr().err.splitlines()) == {
        "ci.yml / lint / Scan: command differs from ci/checks.toml",
        "ci.yml / lint / ./.github/actions/new-check: missing manifest entry",
        "ci.yml / lint / check new-file: missing manifest entry",
        "ci.yml / other / prepare: missing manifest entry",
        "ci.yml / build / ./.github/actions/build: manifest entry has no matching workflow step",
        "ci.yml / lint / prepare: manifest entry has no matching workflow step",
    }


@pytest.mark.parametrize(
    ("name", "reason"),
    [("Extra", "missing manifest entry"), ("Scan", "ambiguous step, give each step a unique name")],
)
def test_one_added_step_blocks_lint_even_if_it_reuses_a_name(manifest_repo, capsys, name, reason):
    workflow = manifest_repo / ".github/workflows/ci.yml"
    extra = f"      - name: {name}\n        run: extra-check\n"
    workflow.write_text(workflow.read_text().replace("  build:", extra + "  build:"))
    assert main(manifest_repo, ("ci.yml",)) == 1
    assert capsys.readouterr().err == f"ci.yml / lint / {name}: {reason}\n"


def test_rejects_changed_composite_command(manifest_repo, capsys):
    action = manifest_repo / ".github/actions/build/action.yml"
    action.write_text(action.read_text().replace("verify --strict", "verify"))
    assert main(manifest_repo, ("ci.yml",)) == 1
    assert capsys.readouterr().err == "ci.yml / build / ./.github/actions/build: command differs from ci/checks.toml\n"


@pytest.mark.parametrize(("scope_globs", "ok"), [('["*.md", "web/*"]', True), ('["*.md"]', False)])
def test_code_scope_must_match_the_workflow_non_code_globs(manifest_repo, capsys, scope_globs, ok):
    manifest = manifest_repo / "ci/checks.toml"
    manifest.write_text(
        f"[scope.code]\nexclude = {scope_globs}\n"
        + manifest.read_text()
        + '\n[[setup]]\nworkflow = "ci.yml"\nci_job = "changes"\nci_step = "./.github/actions/code-changed"\n'
    )
    workflow = manifest_repo / ".github/workflows/ci.yml"
    changes = """  changes:
    steps:
      - uses: ./.github/actions/code-changed
        with:
          non-code: |
            *.md
            web/*
"""
    workflow.write_text(workflow.read_text() + changes)
    assert main(manifest_repo, ("ci.yml",)) == (0 if ok else 1)
    err = "" if ok else "ci.yml / changes: non-code globs ['*.md', 'web/*'] differ from scope 'code' ['*.md']\n"
    assert capsys.readouterr().err == err


@pytest.mark.parametrize("check", ["test", "test / unit", "test / integration", "test / integration shard 2"])
@pytest.mark.parametrize("place", ["policy", "workflow"])
def test_no_receipt_may_cover_the_hosted_test_jobs(manifest_repo, capsys, place, check):
    policy = manifest_repo / ".bugspray/preflight.json"
    policy.parent.mkdir()
    eligible = ["lint", check] if place == "policy" else ["lint"]
    policy.write_text(json.dumps({"eligibleChecks": eligible}))
    # A workflow the manifest does not track can request a receipt too.
    requested = ["lint", check] if place == "workflow" else ["lint"]
    (manifest_repo / ".github/workflows/other.yml").write_text(
        """on: push
jobs:
  changes:
    steps:
      - uses: ./.github/actions/preflight-receipt
        with:
          checks: |
"""
        + "".join(f"            {name}\n" for name in requested)
    )
    assert main(manifest_repo, ("ci.yml",)) == 1
    (error,) = capsys.readouterr().err.splitlines()
    expected = ".bugspray/preflight.json:" if place == "policy" else ".github/workflows/other.yml / changes:"
    assert error.startswith(expected) and repr(check) in error


def test_receipts_may_cover_other_checks(manifest_repo):
    policy = manifest_repo / ".bugspray/preflight.json"
    policy.parent.mkdir()
    policy.write_text('{"eligibleChecks": ["lint", "test / mutation gate 1"]}')
    assert main(manifest_repo, ("ci.yml",)) == 0
