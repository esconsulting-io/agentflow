"""Fail lint if the PR workflows and ci/checks.toml disagree."""

from collections.abc import Iterator
import json
from pathlib import Path
import re
import sys
import tomllib

import yaml

# Keep scope independent of the manifest so removing a whole workflow cannot hide drift.
WORKFLOWS = (
    "ci.yml",
    "package-runtime.yml",
    "quickstart-e2e.yml",
    "load-profiles.yml",
    "mutation-gate.yml",
    "migration-lock.yml",
    "stack-e2e.yml",
)
# The manifest scope equal to each workflow's code-changed `non-code` globs: preflight skips what CI skips.
CHANGE_SCOPES = {"ci.yml": "code", "quickstart-e2e.yml": "quickstart"}
CODE_CHANGED = "./.github/actions/code-changed"
# The required `test` check fails when any test job fails. A receipt for `test`, `test / unit` or a
# `test / integration shard N` would let a pull request merge without hosted database tests, or leave diff coverage
# with part of its data. A receipt for `coverage` would leave the merge risk check without the report it reads.
HOSTED_ONLY = re.compile(r"coverage|test|test / (unit|integration)( .+)?")


def normalized(command: str) -> str:
    """Keep shell command boundaries, quoted text and GitHub expressions intact."""
    expansion = r"\\.|\$\{\{.*?\}\}|\$(?P<var>[A-Za-z_][A-Za-z_0-9]*)"
    pattern = expansion + r"""|'[^']*'|"(?:\\.|[^"\\])*"|[ \t]+"""

    def replace(match: re.Match[str]) -> str:
        token = match[0]
        if token.isspace():
            return " "
        if token.startswith('"'):
            return re.sub(expansion, replace, token)
        if match.lastgroup == "var":
            return "${" + match["var"] + "}"
        return token

    lines = command.replace("\\\n", "").splitlines()
    return "\n".join(re.sub(pattern, replace, line.strip()) for line in lines if line.strip())


def read_yaml(path: Path) -> dict:
    # BaseLoader keeps GitHub's "on" key and shell scalars as strings.
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def action_command(root: Path, action: str, name: str) -> str:
    if not action.startswith("./.github/actions/"):
        raise ValueError("expected a local composite action")
    steps = read_yaml(root / action / "action.yml")["runs"]["steps"]
    matches = [s for s in steps if s.get("name") == name]
    if len(matches) != 1 or "run" not in matches[0]:
        raise ValueError(f"expected one run step named {name!r} in {action}")
    return matches[0]["run"]


def workflow_steps(root: Path, filename: str) -> Iterator[tuple[str, str, dict]]:
    workflow = read_yaml(root / ".github/workflows" / filename)
    events = workflow["on"]
    if "pull_request" not in ([events] if isinstance(events, str) else events):
        raise ValueError(f"{filename}: missing pull_request trigger")
    for job, spec in workflow["jobs"].items():
        if filename == "load-profiles.yml" and job != "checkout-budget":
            continue
        for step in spec.get("steps", []):
            name = step.get("name") or step.get("uses") or step.get("id") or step["run"].strip()
            yield job, name, step


def receipt_problems(root: Path) -> list[str]:
    """Places that let a receipt stand in for a check that must run on hosted CI."""
    errors = []
    policy = root / ".bugspray/preflight.json"
    if policy.exists():
        for name in sorted(filter(HOSTED_ONLY.fullmatch, json.loads(policy.read_text())["eligibleChecks"])):
            errors.append(f".bugspray/preflight.json: {name!r} must run on hosted CI, remove it from eligibleChecks")
    # Every workflow and local action, not only those in the manifest: a lookup anywhere can skip a job.
    for path in sorted((root / ".github").rglob("*.y*ml")):
        document = read_yaml(path)
        owners = document.get("jobs") or {"action": document.get("runs") or {}}
        for job, spec in owners.items():
            for step in spec.get("steps", []):
                if "preflight-receipt" not in step.get("uses", ""):
                    continue
                for name in (line.strip() for line in step["with"]["checks"].splitlines()):
                    if HOSTED_ONLY.fullmatch(name) or "${{" in name:
                        errors.append(
                            f"{path.relative_to(root)} / {job}: a receipt lookup may not request {name!r}, "
                            "name only checks that a receipt may cover"
                        )
    return errors


def problems(root: Path, manifest: dict, workflows: tuple[str, ...]) -> list[str]:
    errors = []
    entries = {}
    for section in ("checks", "setup"):
        for entry in manifest.get(section, []):
            key = entry["workflow"], entry["ci_job"], entry["ci_step"]
            if key in entries:
                errors.append(f"{' / '.join(key)}: duplicate manifest entry")
            entries[key] = section, entry

    receipts = {(wf, job): name for wf, jobs in manifest.get("fast", {}).items() for job, name in jobs.items()}
    for filename in workflows:
        seen = set()
        for job, name, step in workflow_steps(root, filename):
            if step.get("uses") == CODE_CHANGED:
                scope = CHANGE_SCOPES.get(filename)
                globs = step["with"]["non-code"].split()
                exclude = manifest.get("scope", {}).get(scope, {}).get("exclude")
                if globs != exclude:
                    errors.append(f"{filename} / {job}: non-code globs {globs} differ from scope {scope!r} {exclude}")
            if step.get("uses") == "./.github/actions/preflight-receipt":
                receipt = receipts.pop((filename, job), None)
                if receipt is not None and step["with"]["checks"].splitlines() != [receipt]:
                    errors.append(f"{filename} / {job}: expected receipt check {receipt!r}")
            key = filename, job, name
            label = " / ".join(key)
            if key in seen:
                errors.append(f"{label}: ambiguous step, give each step a unique name")
                continue
            seen.add(key)
            record = entries.pop(key, None)
            if record is None:
                errors.append(f"{label}: missing manifest entry")
                continue
            section, entry = record
            if section == "setup" and "command" not in entry:
                continue
            actual = step.get("run")
            expected = entry["command"]
            if "action_step" in entry:
                try:
                    actual = action_command(root, step.get("uses", ""), entry["action_step"])
                except ValueError as exc:
                    errors.append(f"{label}: {exc}")
                    continue
                expected = entry.get("ci_setup", "") + "\n" + expected
            if actual is None or normalized(actual) != normalized(expected):
                errors.append(f"{label}: command differs from ci/checks.toml")

    for filename, job in receipts:
        errors.append(f"{filename} / {job}: missing receipt lookup")
    for key in entries:
        errors.append(f"{' / '.join(key)}: manifest entry has no matching workflow step")
    return errors


def main(root: Path = Path("."), workflows: tuple[str, ...] = WORKFLOWS) -> int:
    try:
        manifest = tomllib.loads((root / "ci/checks.toml").read_text())
        errors = problems(root, manifest, workflows) + receipt_problems(root)
    except (OSError, KeyError, ValueError, yaml.YAMLError) as exc:
        print(f"Cannot check preflight manifest: {exc}", file=sys.stderr)
        return 1
    if errors:
        print(*errors, sep="\n", file=sys.stderr)
        return 1
    print(f"Preflight manifest matches {len(manifest['checks'])} checks. 0 missing steps.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
