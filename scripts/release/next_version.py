"""Plan a Core release: which channel, which number, which commit, and which earlier releases it is compared with.

Nobody types a version (docs/releasing.md, 2.1). `pyproject.toml` at the commit holds the plain base version of the
next release (for example 0.3.0); the cut adds the channel suffix:

- `alpha` (on demand, from `main`): `0.3.0aN` while the base already has an `aN` stream (only 0.3.0 does), otherwise
  `X.Y.Z.devN`. Refused once the base has a release candidate: the rc's Release PR moves `main` to the next minor, and
  on-demand builds continue there as `.devN`.
- `rc` (daily, from `main` or a `release/X.Y` branch): `X.Y.ZrcN`.
- `stable`: promotion of an existing rc. The commit is the rc tag's commit and the version is the plain base, so the
  stable version always equals `pyproject.toml` at the released commit.

Numbers are one more than the highest existing tag of the same base and channel; failed numbers are never reused.
A commit is never released twice in the same channel, and a stable release is never cut twice.

Releases cut before Core moved repository count too: `release-history/legacy-releases.json` (written by
`legacy_ledger.py`) lists them with their commits and the repository each lives in (`agentflow-legacy` or
`agentflow-interim`), so numbering continues above the last recorded release and a commit a recorded release shipped
is not shipped again in the same channel. Before a move the ledger can already list releases whose tags are still in
this repository; counting them twice changes nothing. Once their tags live only in the earlier repository, such an rc
cannot be promoted to stable here, and release notes start from the first tag in this repository.

Usage (the release cut workflow runs this after `git fetch --tags`):

    python scripts/release/next_version.py --channel alpha|rc|stable --commit <sha> --ref refs/heads/main \
        [--rc-tag v0.3.0rc1] [--github-output "$GITHUB_OUTPUT"]
    python scripts/release/next_version.py --previous-of v0.3.0rc2     # notes start tag, or nothing
"""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import tomllib

_NUMBER = r"(?:0|[1-9][0-9]*)"
BASE_VERSION = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}")
RELEASE_TAG = re.compile(rf"v(?P<base>{_NUMBER}\.{_NUMBER}\.{_NUMBER})(?:(?P<kind>a|rc|\.dev)(?P<number>[1-9][0-9]*))?")
RELEASE_BRANCH = re.compile(rf"refs/heads/release/(?P<line>{_NUMBER}\.{_NUMBER})")
CHANNELS = ("alpha", "rc", "stable")
# PEP 440 order within one base: .devN < aN < rcN < final.
_STAGE = {".dev": 0, "a": 1, "rc": 2, None: 3}
LEDGER = Path("release-history") / "legacy-releases.json"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class ReleaseRefused(ValueError):
    """The cut must not happen; the message says why."""


@dataclass(frozen=True, order=True)
class Release:
    """A release tag, ordered by PEP 440."""

    key: tuple[int, int, int, int, int]
    tag: str

    @property
    def base(self) -> str:
        return ".".join(str(part) for part in self.key[:3])

    @property
    def channel(self) -> str:
        """`stable`, `rc` or `alpha` (dev builds are the on-demand channel after 0.3.0, so they share its name)."""
        return {3: "stable", 2: "rc"}.get(self.key[3], "alpha")

    @property
    def version(self) -> str:
        return self.tag[1:]


def parse_release(tag: str) -> Release | None:
    match = RELEASE_TAG.fullmatch(tag)
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match["base"].split("."))
    return Release((major, minor, patch, _STAGE[match["kind"]], int(match["number"] or 0)), tag)


def releases(tags: list[str]) -> list[Release]:
    return sorted(release for tag in tags if (release := parse_release(tag)) is not None)


def legacy_releases(path: Path) -> dict[str, str]:
    """Tag -> commit of every release in the ledger at `path`; no ledger means no legacy releases."""
    if not path.exists():
        return {}
    ledger = json.loads(path.read_text())
    if not isinstance(ledger, dict) or not isinstance(ledger.get("releases"), list):
        raise ReleaseRefused(f"{path} must be an object with a releases list")
    commits: dict[str, str] = {}
    for entry in ledger["releases"]:
        tag, commit, repository = entry.get("tag"), entry.get("commit"), entry.get("repository")
        if not isinstance(tag, str) or parse_release(tag) is None:
            raise ReleaseRefused(f"{path} lists {tag!r}, which is not a release tag")
        if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
            raise ReleaseRefused(f"{path} must name the repository of {tag} as owner/name, not {repository!r}")
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise ReleaseRefused(f"{path} lists {tag} at {commit!r}, which is not a full commit SHA")
        if tag in commits:
            raise ReleaseRefused(f"{path} lists {tag} twice")
        commits[tag] = commit
    return commits


def base_version(pyproject_text: str) -> str:
    version = tomllib.loads(pyproject_text)["project"]["version"]
    if not BASE_VERSION.fullmatch(version):
        raise ReleaseRefused(
            f"pyproject.toml must hold the plain base version of the next release (like 0.3.0), not {version!r}"
        )
    return version


def _next_number(base: str, kind: str, known: list[Release]) -> int:
    stage = _STAGE[kind]
    return max((r.key[4] for r in known if r.base == base and r.key[3] == stage), default=0) + 1


def next_tag(channel: str, base: str, known: list[Release]) -> str:
    """The next tag for an alpha/dev or rc cut of `base`, refusing what 2.1 does not allow."""
    if any(r.base == base and r.channel == "stable" for r in known):
        raise ReleaseRefused(
            f"{base} is already released as stable; merge the Release {base} PR (it moves pyproject.toml on) first"
        )
    if channel == "rc":
        return f"v{base}rc{_next_number(base, 'rc', known)}"
    if channel != "alpha":
        raise ReleaseRefused(f"unknown channel {channel!r}")
    if any(r.base == base and r.channel == "rc" for r in known):
        raise ReleaseRefused(
            f"{base} already has a release candidate; on-demand builds continue on the next minor once the "
            f"Release PR for that rc moves pyproject.toml on. Merge it, or cut another rc."
        )
    if any(r.base == base and r.key[3] == _STAGE["a"] for r in known):
        return f"v{base}a{_next_number(base, 'a', known)}"
    return f"v{base}.dev{_next_number(base, '.dev', known)}"


def refuse_released_commit(commit: str, tags_at_commit: list[str], channel: str = "alpha") -> None:
    """One commit ships at most once per channel; an rc may reuse an alpha's commit, a stable reuses its rc's."""
    at_commit = [r for tag in tags_at_commit if (r := parse_release(tag)) is not None]
    blocking = {
        "alpha": at_commit,
        "rc": [r for r in at_commit if r.channel in ("rc", "stable")],
        "stable": [r for r in at_commit if r.channel == "stable"],
    }[channel]
    if blocking:
        raise ReleaseRefused(
            f"{commit} is already released as {', '.join(sorted(r.tag for r in blocking))}; "
            "merge a change before cutting again"
        )


def check_source_ref(ref: str, channel: str, base: str) -> None:
    """`main` cuts every channel; a `release/X.Y` branch cuts only rc and stable patches of X.Y."""
    if ref == "refs/heads/main":
        return
    branch = RELEASE_BRANCH.fullmatch(ref)
    if branch is None:
        raise ReleaseRefused(f"Cut releases from main or a release/X.Y branch, not {ref}. Use Preview build instead.")
    if channel == "alpha":
        raise ReleaseRefused(f"{ref} is a patch branch: cut an rc there, alphas and dev builds come from main")
    if not base.startswith(f"{branch['line']}."):
        line = branch["line"]
        raise ReleaseRefused(f"pyproject.toml on {ref} says {base}; a release/{line} branch ships only {line}.Z")


def previous_release(tag: str, merged: list[str]) -> str | None:
    """Notes start: the latest earlier release of the same channel that is an ancestor of `tag`.

    For rc the previous rc or stable counts; with none (the first rc), the latest earlier release of any channel.
    """
    current = parse_release(tag)
    if current is None:
        raise ReleaseRefused(f"{tag!r} is not a release tag")
    earlier = [r for r in releases(merged) if r < current and r.tag != tag]
    same = {
        "alpha": [r for r in earlier if r.channel == "alpha"],
        "rc": [r for r in earlier if r.channel in ("rc", "stable")],
        "stable": [r for r in earlier if r.channel == "stable"],
    }[current.channel]
    if not same and current.channel == "rc":
        same = earlier
    return same[-1].tag if same else None


REHEARSED_ALPHAS = 5


def rehearsal_baselines(
    candidate: str, known: list[Release], *, published: set[str] | None = None, alphas: int = REHEARSED_ALPHAS
) -> list[str]:
    """Versions a candidate must upgrade from (2.2), all derived from Core's own releases, all older than it.

    The last stable, the previous rc, and the latest `alphas` on-demand builds (alpha or dev), which cover any version
    a consumer keeps pinned near the head (an auto-pin bot does). Only published releases count: a tag whose
    publication failed has no wheel to install. A consumer pin is added by the workflow when it can read it.
    """
    current = parse_release(candidate)
    if current is None:
        raise ReleaseRefused(f"{candidate!r} is not a release tag")
    older = [r for r in known if r < current and (published is None or r.tag in published)]
    picks = [
        next((r for r in reversed(older) if r.channel == "stable"), None),
        next((r for r in reversed(older) if r.channel == "rc"), None),
        *([r for r in older if r.channel == "alpha"][-alphas:] if alphas else []),
    ]
    return [r.version for r in sorted({r for r in picks if r is not None})]


def _git(repository: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repository, text=True)


def _is_ancestor(repository: Path, commit: str, ref: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", commit, ref], cwd=repository).returncode == 0


def plan(
    repository: Path,
    commit: str,
    *,
    channel: str = "alpha",
    ref: str = "refs/heads/main",
    rc_tag: str | None = None,
    skip_unchanged: bool = False,
    published: set[str] | None = None,
) -> dict[str, str]:
    if channel not in CHANNELS:
        raise ReleaseRefused(f"channel must be one of {', '.join(CHANNELS)}, not {channel!r}")
    tags = set(_git(repository, "tag", "--list", "v*").split())
    legacy = legacy_releases(repository / LEDGER)
    known = releases(sorted(tags | set(legacy)))
    if published is not None:
        published = published | set(legacy)
    if channel == "stable":
        promoted = parse_release(rc_tag or "")
        if promoted is None or promoted.channel != "rc":
            raise ReleaseRefused(f"a stable release promotes an rc tag (like v0.3.0rc1), not {rc_tag!r}")
        if promoted not in known:
            raise ReleaseRefused(f"{rc_tag} does not exist")
        if rc_tag not in tags:
            raise ReleaseRefused(
                f"{rc_tag} is a legacy release (release-history/legacy-releases.json) whose tag is only in the "
                "repository the ledger names for it; cut a new rc here and promote that"
            )
        commit = f"refs/tags/{rc_tag}"
    elif rc_tag:
        raise ReleaseRefused("--rc-tag is only for a stable promotion")
    sha = _git(repository, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    base = base_version(_git(repository, "show", f"{sha}:pyproject.toml"))
    check_source_ref(ref, channel, base)
    tags_at_commit = sorted(
        set(_git(repository, "tag", "--points-at", sha).split()) | {tag for tag, at in legacy.items() if at == sha}
    )
    if (
        skip_unchanged
        and channel == "rc"
        and any((r := parse_release(tag)) is not None and r.channel == "rc" for tag in tags_at_commit)
    ):
        return {"skip": "true", "commit": sha, "channel": channel, "reason": f"{sha} already has a release candidate"}
    refuse_released_commit(sha, tags_at_commit, channel)
    if channel == "stable":
        assert rc_tag is not None and promoted is not None
        if promoted.base != base:
            raise ReleaseRefused(f"{rc_tag} was cut with pyproject.toml {base}; a stable must equal pyproject.toml")
        if any(r.base == base and r.channel == "stable" for r in known):
            raise ReleaseRefused(f"{base} is already released")
        ref_sha = _git(repository, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        if not _is_ancestor(repository, sha, ref_sha):
            raise ReleaseRefused(f"{rc_tag} is not on {ref}; promote from the branch it was cut from")
        tag = f"v{base}"
    else:
        tag = next_tag(channel, base, known)
    candidate = parse_release(tag)
    assert candidate is not None
    return {
        "skip": "false",
        "tag": tag,
        "version": tag[1:],
        "commit": sha,
        "base": base,
        "channel": channel,
        "source_ref": ref,
        "prerelease": "false" if channel == "stable" else "true",
        "promoted_from": rc_tag or "",
        "baselines": " ".join(rehearsal_baselines(tag, known, published=published)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--channel", choices=CHANNELS, default="alpha")
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--ref", default="refs/heads/main", help="the branch the cut runs on")
    parser.add_argument("--rc-tag", help="stable only: the release candidate to promote")
    parser.add_argument("--skip-unchanged", action="store_true", help="rc only: succeed quietly if already cut")
    parser.add_argument(
        "--published-tags", type=Path, help="file listing published release tags; only these are rehearsal baselines"
    )
    parser.add_argument("--previous-of", metavar="TAG", help="print the notes start tag for TAG and exit")
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--github-output", type=Path, help="append key=value lines for GitHub Actions")
    args = parser.parse_args()
    try:
        if args.previous_of:
            merged = _git(args.repository, "tag", "--list", "v*", "--merged", f"refs/tags/{args.previous_of}").split()
            print(previous_release(args.previous_of, merged) or "")
            return
        result = plan(
            args.repository,
            args.commit,
            channel=args.channel,
            ref=args.ref,
            rc_tag=args.rc_tag,
            skip_unchanged=args.skip_unchanged,
            published=set(args.published_tags.read_text().split()) if args.published_tags else None,
        )
    except ReleaseRefused as refusal:
        raise SystemExit(f"Release refused: {refusal}") from None
    print(json.dumps(result, indent=2))
    if args.github_output:
        with args.github_output.open("a") as output:
            output.writelines(f"{key}={value}\n" for key, value in result.items())


if __name__ == "__main__":
    main()
