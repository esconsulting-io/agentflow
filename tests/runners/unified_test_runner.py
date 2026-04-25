#!/usr/bin/env python3
"""Compatibility wrapper around pytest-native AgentFlow test gates.

The old unified runner maintained its own discovery catalogue and missed most
of the tree. Keep this entrypoint only for Makefile/backwards compatibility;
pytest collection and marker/path selection are the source of truth.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess

PROJECT_ROOT = Path(__file__).resolve().parents[2]

PROFILE_ARGS: dict[str, list[str]] = {
    "quick": [
        "tests/unit",
        "tests/contract",
        "-m",
        "not slow and not real_api and not live",
        "--no-cov",
    ],
    "unit": [
        "tests/unit",
        "-m",
        "not slow and not real_api and not live",
        "--no-cov",
    ],
    "contract": [
        "tests/contract",
        "-m",
        "not slow and not real_api and not live",
        "--no-cov",
    ],
    "core": [
        "tests/unit",
        "tests/contract",
        "tests/component",
        "-m",
        "not slow and not real_api and not live",
        "--no-cov",
    ],
    "integration": [
        "tests/integration",
        "tests/security",
        "-m",
        "not real_api and not live",
        "--no-cov",
    ],
    "ci": [
        "tests",
        "-m",
        "not real_api and not flaky and not slow and not very_slow and not live and not component",
    ],
    "system": [
        "tests/e2e",
        "tests/api",
        "-m",
        "e2e or live or real_api",
        "--no-cov",
    ],
    "eval": [
        "tests/unit/scripts/eval",
        "tests/unit/scripts/test_eval_run.py",
        "tests/unit/scripts/test_eval_utils.py",
        "--no-cov",
    ],
    "full": ["tests"],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run AgentFlow pytest profiles. Prefer direct `uv run pytest ...` commands in new docs/CI.",
    )
    parser.add_argument("--profile", choices=sorted(PROFILE_ARGS), default="quick")
    parser.add_argument("--verbose", action="store_true", help="Add -vv to the pytest command.")
    parser.add_argument("--parallel", type=int, help="Run with pytest-xdist using the given worker count.")
    parser.add_argument("--failed-only", action="store_true", help="Rerun last failures with pytest --lf.")
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Extra pytest args after `--`, for example: -- -k streaming",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    extra_args = [arg for arg in args.pytest_args if arg != "--"]

    if args.profile == "ci":
        command = ["bash", "scripts/run_ci_tests.sh"]
        if args.parallel:
            command.extend(["-n", str(args.parallel)])
        if args.failed_only:
            command.append("--lf")
        command.extend(extra_args)
        env = os.environ.copy()
        env.setdefault("AWS_EC2_METADATA_DISABLED", "true")
        print("Deprecated wrapper: CI profile delegates to scripts/run_ci_tests.sh.", flush=True)
        print("Running:", " ".join(command), flush=True)
        return subprocess.call(command, cwd=PROJECT_ROOT, env=env)

    pytest_args = ["pytest", *PROFILE_ARGS[args.profile]]

    if args.verbose:
        pytest_args.append("-vv")
    if args.parallel:
        pytest_args.extend(["-n", str(args.parallel)])
    if args.failed_only:
        pytest_args.append("--lf")
    pytest_args.extend(extra_args)

    env = os.environ.copy()
    env.setdefault("AWS_EC2_METADATA_DISABLED", "true")

    print("Deprecated wrapper: pytest is the source of truth.", flush=True)
    print("Running:", " ".join(pytest_args), flush=True)
    return subprocess.call(pytest_args, cwd=PROJECT_ROOT, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
