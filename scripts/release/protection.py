"""Core's branch and tag protections, as code.

The rulesets below are the whole policy (docs/releasing.md, section 2.5):

- Release tags (`v*`): only the agentflow-release GitHub App may create them; nobody may move or delete them.
  Hand-pushed tags are rejected, so every release goes through the Release cut workflow.
- Archive tags (`archive/*`): anyone with write access may create one; nobody may move or delete it.
- The default branch: no deletion, no force-push, squash-merge PRs with one approval and resolved threads, with the
  two existing PR bypasses kept. This matches the live "main" ruleset and is listed here so drift shows up in the plan.

By default this prints a plan (what would change) and changes nothing. `--apply` makes the changes and needs a
repository admin's `gh` login. Apply only with the preview build workflow in place (docs/releasing.md, section 2.1),
so nobody loses a way to build an experiment when hand tags stop working.

    python scripts/release/protection.py --release-app-id <id>            # plan
    python scripts/release/protection.py --release-app-id <id> --apply    # change GitHub
"""

import argparse
import json
import subprocess
import sys
from typing import Any

REPOSITORY = "esconsulting-io/agentflow"
COMPARED_FIELDS = ("target", "enforcement", "conditions", "rules", "bypass_actors")


def _ref_condition(*include: str) -> dict[str, Any]:
    return {"ref_name": {"include": list(include), "exclude": []}}


def desired_rulesets(release_app_id: int) -> list[dict[str, Any]]:
    return [
        {
            "name": "Core release tags",
            "target": "tag",
            "enforcement": "active",
            "conditions": _ref_condition("refs/tags/v*"),
            "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
            "bypass_actors": [{"actor_id": release_app_id, "actor_type": "Integration", "bypass_mode": "always"}],
        },
        {
            "name": "Archive tags",
            "target": "tag",
            "enforcement": "active",
            "conditions": _ref_condition("refs/tags/archive/*"),
            "rules": [{"type": "update"}, {"type": "deletion"}],
            "bypass_actors": [],
        },
        {
            "name": "main",
            "target": "branch",
            "enforcement": "active",
            "conditions": _ref_condition("~DEFAULT_BRANCH"),
            "rules": [
                {"type": "deletion"},
                {"type": "non_fast_forward"},
                {
                    "type": "pull_request",
                    "parameters": {
                        "required_approving_review_count": 1,
                        "dismiss_stale_reviews_on_push": False,
                        "required_reviewers": [],
                        "require_code_owner_review": False,
                        "dismissal_restriction": {"enabled": False, "allowed_actors": []},
                        "require_last_push_approval": False,
                        "required_review_thread_resolution": True,
                        "require_extra_approval_for_unattributed_changes": True,
                        "allowed_merge_methods": ["squash"],
                    },
                },
            ],
            # chafreaky and alecjuknievich may merge without the PR rules, as they could before this policy was code.
            "bypass_actors": [
                {"actor_id": 4400527, "actor_type": "User", "bypass_mode": "pull_request"},
                {"actor_id": 73088339, "actor_type": "User", "bypass_mode": "pull_request"},
            ],
        },
    ]


def _normalized(ruleset: dict[str, Any]) -> dict[str, Any]:
    normalized = {field: ruleset.get(field) for field in COMPARED_FIELDS}
    normalized["bypass_actors"] = sorted(
        (actor for actor in normalized["bypass_actors"] or []), key=lambda actor: json.dumps(actor, sort_keys=True)
    )
    normalized["rules"] = sorted(normalized["rules"] or [], key=lambda rule: rule["type"])
    for condition in (normalized["conditions"] or {}).values():
        for key in ("include", "exclude"):
            condition[key] = sorted(condition.get(key, []))
    return normalized


def plan(desired: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any], int | None]]:
    """Return (action, ruleset, existing id) for every ruleset that must be created or updated."""
    by_name = {ruleset["name"]: ruleset for ruleset in current}
    changes = []
    for ruleset in desired:
        existing = by_name.get(ruleset["name"])
        if existing is None:
            changes.append(("create", ruleset, None))
        elif _normalized(existing) != _normalized(ruleset):
            changes.append(("update", ruleset, existing["id"]))
    return changes


def _gh(*args: str, payload: dict[str, Any] | None = None) -> Any:
    command = ["gh", "api", *args]
    if payload is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command, input=json.dumps(payload) if payload is not None else None, capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout) if result.stdout.strip() else None


def current_rulesets(repository: str) -> list[dict[str, Any]]:
    summaries = _gh(f"repos/{repository}/rulesets", "--paginate")
    return [
        _gh(f"repos/{repository}/rulesets/{summary['id']}")
        for summary in summaries
        if summary.get("source_type") == "Repository"
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--release-app-id", type=int, required=True, help="numeric App id of agentflow-release")
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--apply", action="store_true", help="change GitHub (needs a repository admin)")
    args = parser.parse_args()

    changes = plan(desired_rulesets(args.release_app_id), current_rulesets(args.repository))
    if not changes:
        print("Protections match the policy. Nothing to change.")
        return
    for action, ruleset, _ in changes:
        print(f"{action}: {ruleset['name']}")
        print(json.dumps(ruleset, indent=2))
    if not args.apply:
        print(f"\n{len(changes)} change(s) planned. Re-run with --apply to make them.", file=sys.stderr)
        return
    for action, ruleset, existing_id in changes:
        if action == "create":
            _gh(f"repos/{args.repository}/rulesets", "--method", "POST", payload=ruleset)
        else:
            _gh(f"repos/{args.repository}/rulesets/{existing_id}", "--method", "PUT", payload=ruleset)
        print(f"{action}d: {ruleset['name']}")


if __name__ == "__main__":
    main()
