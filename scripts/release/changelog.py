"""Write a published rc or stable release into `CHANGELOG.md` and move `main` on to the next minor (2.3).

The publisher runs this on a checkout of `main` after an rc or stable release is published, then opens a
"Release X.Y.Z" PR with the result. Each release gets a section under "Unreleased" with the notes GitHub generated
from the PRs merged since the previous release of the same channel.

The first rc of a base also moves `pyproject.toml` (and the project entry in `uv.lock`) from that base to the next
minor, because the rc's commit is the candidate and `main` continues as the next line: on-demand builds become
`X.Y+1.0.devN` and next week's rc is `X.Y+1.0rc1`. A stable release does the same if that has not happened yet.
The same bump rewrites the Core version that `examples/hello_extension` pins, because that example must stay exactly
what `agentflow extension new` generates (tests/component/test_extension_scaffold.py).
Minor or major jumps beyond that stay a human PR to `pyproject.toml` (docs/releasing.md, 2.1).

    python scripts/release/changelog.py --tag v0.3.0rc1 --notes notes.md --date 2026-12-07 [--evidence evidence.json] \
        [--source-ref refs/heads/main] [--root .]
"""

import argparse
import json
from pathlib import Path
import re
import tomllib

RELEASE_TAG = re.compile(r"v(?P<base>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:rc[1-9][0-9]*)?")
UNRELEASED = re.compile(r"^## \[?Unreleased\]?\s*$", re.MULTILINE)
SECTION = re.compile(r"^## ", re.MULTILINE)
# Every place the generated Hello example pins the Core version, as `str.format` patterns of that version.
EXAMPLE_VERSION_PINS = {
    "examples/hello_extension/pyproject.toml": ('"agentflow-backend[brand]=={}"',),
    "examples/hello_extension/Dockerfile": ("ARG AGENTFLOW_IMAGE=agentflow:{}\n",),
    "examples/hello_extension/README.md": ("pins agentflow-backend {} ", "agentflow:{}"),
}


def risk_details(evidence: dict) -> list[str]:
    """One line per rehearsed baseline that makes rollback unsafe, from the release evidence."""
    lines = []
    for baseline in evidence.get("rehearsal", {}).get("baselines", []):
        if baseline.get("upgrade") != "passed":
            continue
        reasons = []
        if baseline.get("previous_starts_on_new_schema") is not True:
            reasons.append("the previous server does not start on the upgraded schema")
        incompatible = baseline.get("backward_incompatible_revisions") or []
        if incompatible:
            names = ", ".join(f"`{name}`" for name in incompatible)
            reasons.append(f"applies migrations declared not backward compatible: {names}")
        shrunk = sorted((baseline.get("row_changes") or {}).get("tables_with_fewer_rows") or {})
        if shrunk:
            reasons.append(f"leaves fewer rows in {', '.join(f'`{name}`' for name in shrunk)}")
        if reasons:
            lines.append(f"From `{baseline['version']}`: {'; '.join(reasons)}.")
    return lines


def changelog_section(
    version: str, date: str, notes: str, *, migration_risky: bool, risks: list[str] | None = None
) -> str:
    body = notes.strip() or "No user-visible changes."
    # Generated notes use "## What's Changed"; demote their headings below the release heading.
    body = re.sub(r"^(#{2,5}) ", lambda match: "#" + match[1] + " ", body, flags=re.MULTILINE)
    warning = ""
    if migration_risky:
        warning = (
            "> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by "
            "redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; "
            "never downgrade the database.\n" + "".join(f">\n> - {line}\n" for line in risks or []) + "\n"
        )
    return f"## [{version}] - {date}\n\n{warning}{body}\n\n"


def insert_section(changelog: str, version: str, section: str) -> str:
    if re.search(rf"^## \[{re.escape(version)}\]", changelog, re.MULTILINE):
        raise ValueError(f"CHANGELOG.md already has a section for {version}")
    unreleased = UNRELEASED.search(changelog)
    start = unreleased.end() if unreleased else 0
    following = SECTION.search(changelog, start + 1 if unreleased else 0)
    position = following.start() if following else len(changelog)
    prefix = changelog[:position]
    if not prefix.endswith("\n\n"):
        prefix = prefix.rstrip("\n") + "\n\n"
    return prefix + section + changelog[position:]


def next_minor(base: str) -> str:
    major, minor, _ = (int(part) for part in base.split("."))
    return f"{major}.{minor + 1}.0"


def bump_project_version(pyproject: str, lock: str, old: str, new: str) -> tuple[str, str]:
    if tomllib.loads(pyproject)["project"]["version"] != old:
        raise ValueError(f"pyproject.toml is not at {old}")
    pyproject = pyproject.replace(f'version = "{old}"', f'version = "{new}"', 1)
    entry = f'name = "agentflow-backend"\nversion = "{old}"\n'
    if lock.count(entry) != 1:
        raise ValueError("uv.lock must hold exactly one agentflow-backend entry at the old version")
    lock = lock.replace(entry, f'name = "agentflow-backend"\nversion = "{new}"\n')
    return pyproject, lock


def bump_example_pins(relative: str, text: str, old: str, new: str) -> str:
    """Move one example file's Core pins from `old` to `new`, refusing a pin or mention this script does not know."""
    for pattern in EXAMPLE_VERSION_PINS[relative]:
        if pattern.format(old) not in text:
            raise ValueError(f"{relative} must pin {pattern.format(old)!r}; update EXAMPLE_VERSION_PINS")
        text = text.replace(pattern.format(old), pattern.format(new))
    if old in text:
        raise ValueError(f"{relative} mentions {old} outside EXAMPLE_VERSION_PINS; add the new pin there")
    return text


def apply(
    root: Path,
    *,
    tag: str,
    notes: str,
    date: str,
    migration_risky: bool,
    source_ref: str,
    risks: list[str] | None = None,
) -> list[str]:
    """Edit the checkout of `main` at `root`; return a one-line description of each change."""
    match = RELEASE_TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"Release PRs are for rc and stable releases, not {tag!r}")
    version, base = tag[1:], match["base"]
    changes = []
    changelog_path = root / "CHANGELOG.md"
    section = changelog_section(version, date, notes, migration_risky=migration_risky, risks=risks)
    changelog_path.write_text(insert_section(changelog_path.read_text(), version, section))
    changes.append(f"CHANGELOG.md: add {version}")
    pyproject_path, lock_path = root / "pyproject.toml", root / "uv.lock"
    current = tomllib.loads(pyproject_path.read_text())["project"]["version"]
    # Patch releases from release/X.Y leave main's version alone.
    if source_ref == "refs/heads/main" and current == base:
        new = next_minor(base)
        pyproject, lock = bump_project_version(pyproject_path.read_text(), lock_path.read_text(), base, new)
        examples = {relative: (root / relative).read_text() for relative in EXAMPLE_VERSION_PINS}
        examples = {relative: bump_example_pins(relative, text, base, new) for relative, text in examples.items()}
        pyproject_path.write_text(pyproject)
        lock_path.write_text(lock)
        for relative, text in examples.items():
            (root / relative).write_text(text)
        changes.append(f"pyproject.toml: {base} -> {new} (main continues as the next minor)")
        changes.append(f"examples/hello_extension: Core pins {base} -> {new}")
    return changes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--notes", type=Path, required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--evidence", type=Path, help="release-evidence.json: flags and explains migration risk")
    parser.add_argument("--source-ref", default="refs/heads/main")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    evidence = json.loads(args.evidence.read_text()) if args.evidence else {}
    for change in apply(
        args.root,
        tag=args.tag,
        notes=args.notes.read_text(),
        date=args.date,
        migration_risky=bool(evidence.get("migration_risky")),
        source_ref=args.source_ref,
        risks=risk_details(evidence),
    ):
        print(change)


if __name__ == "__main__":
    main()
