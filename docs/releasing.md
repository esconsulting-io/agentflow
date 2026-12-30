# Releasing AgentFlow Core

How Core versions, builds, qualifies and publishes its releases. Section 4a is the operating procedure. The workflows
and scripts named here are the source of truth; this page explains them.

Terms used below:

- A **consumer** is a downstream deployment that installs Core (usually through its own `AgentFlowExtension` repository)
  and pins an exact Core release in its `agentflow-package.lock`.
- The **reference deployment** is the consumer whose development environment (`dev-next`) soaks release candidates
  before they are promoted to stable. It is configured, not named: the repository variables
  `REFERENCE_ROLLOUT_REPOSITORY` (the repository whose `publish-image.yml` deploys dev-next and whose
  `agentflow-package.lock` holds its pin) and `REFERENCE_SUITE_REPOSITORY` (the repository whose `dev-next-e2e.yml`
  tests it).

---

## 1. Overview

```text
 PR merges ──► main  (protected, required checks, the only development line)
                 │
        Release cut workflow  (manual dispatch, or the daily rc schedule)
          • allocates the next version itself      • refuses a SHA that already has a release
          • builds wheel + sdist once              • rehearses: clean install + migration upgrades
          • release App creates the tag            • runs the full e2e suite on the built wheel
                 │
      immutable GitHub Release + manifest (wheel, sdist, requirements, evidence)
                 │                                   └── behind a flag: PyPI + public GHCR
   consumers pin an exact version + hash; merging the pin deploys their dev environment
```

- Core ships as one Python wheel, `agentflow-backend`.
- Nobody picks a version number or pushes a tag. Release tags can only be created by the release GitHub App, which
  only the Release cut workflow uses.
- Consumers adopt a published release through their own pin PR and deployment workflow. Core holds no credential that
  writes to a consumer repository.

## 2. Policy

### 2.1 Versions

- One source of truth: `[project].version` in `pyproject.toml` holds the **next release** (for example `0.3.0`).
  The cut workflow stamps the pre-release suffix into the build copy only. A stable cut requires the build version to
  equal `pyproject.toml` exactly.
- PEP 440 channels, in order:

  | Channel | Form | Who uses it | Cut by |
  |---|---|---|---|
  | alpha (until a minor's first rc) | `X.Y.ZaN` | Consumers' fast iteration | workflow, on demand |
  | dev (after the first rc of a minor) | `X.Y.Z.devN` | Same, private channel only | workflow, on demand |
  | release candidate | `X.Y.ZrcN` | Consumers' dev environments, then public | workflow, daily (Mon–Fri) |
  | stable | `X.Y.Z`, patches `X.Y.Z+1` | Production and public users | promotion of a qualified rc |

  The rc's commit is the candidate, and `main` moves on to the next minor when the rc's Release PR merges (2.3), so
  on-demand builds become `X.Y+1.0.devN` right after the rc. Until that PR merges, `main` cannot cut on demand (only
  another rc).
- A **stable** release is a promotion: the tag `X.Y.Z` goes on the exact commit of a qualified rc, so the stable
  version always equals `pyproject.toml` at that commit. Nothing is rebuilt from a different commit.
- Bumping the minor (beyond the automatic one) or the major is a human PR to `pyproject.toml` and `uv.lock`.
- **Patches** are main-first: the fix merges to `main`, then a PR cherry-picks it onto `release/X.Y`, and Release cut
  runs on that branch to cut `X.Y.Z+1rcN` and promote it (section 4a). A conflicting fix waits for the next minor.
- Numbers come from tags already released (`max + 1`). A failed cut keeps its tag and draft release; the next attempt
  gets a new number.
- **Previews (experiments).** To try out a long-running branch, dispatch **Preview build** on any branch, any time. It
  is versioned `X.Y.Z.devN+g<sha>`. The `+g<sha>` local version means PyPI rejects it, so a preview can never be
  published by accident, and it creates no tag. Its manifest records whether the branch adds migrations that are not
  on `main`. A preview can go anywhere except production, including a consumer's own `main` and dev environment. Two
  hard rules: a preview with off-`main` migrations never runs against a shared database (it would leave the schema
  somewhere no release can upgrade from), and a production release never pins a preview. Preview artifacts expire with
  CI retention (about 90 days) and are not rollback targets.

### 2.2 Compatibility policy

Published as [`docs/compatibility.md`](compatibility.md). In short:

- **HTTP API:** additive changes in a minor; removals only after one minor of deprecation (the API-contract workflows
  detect breaking changes on PRs).
- **Extension contract:** while Core is `0.x`, only `agentflow_core.extensions` is supported, and a minor may break the
  rest. `EXTENSION_API_VERSION` bumps on any breaking change to it.
- **Migrations:** supported upgrades are from the previous two minors and every version a known consumer pins.
  Downgrades are refused. The runtime's readiness check accepts a newer schema so that rollback stays possible;
  rollback means redeploying the previous image on the new schema, which the rehearsal checks (2.4).

### 2.3 Release notes

- Every cut generates notes from the PRs merged since the previous release of the same channel, grouped by label
  (`.github/release.yml` categories), and puts them in the GitHub Release body.
- For an rc or stable cut, the workflow also opens a "Release X.Y.Z" PR that writes that section into `CHANGELOG.md`
  (flagged **migration-risky** when the rehearsal says so) and, the first time a base is cut, moves `main`'s
  `pyproject.toml` to the next minor. The stable tag is not cut from that PR: it promotes the rc's commit, and its
  Release PR records the notes afterwards.
- The Release PR merges itself once the required checks pass (GitHub auto-merge, enabled by the release App). Left
  open, it blocks on-demand builds, because the base already has an rc, and later Release PRs pile up behind it.
  `RELEASE_PR_AUTO_MERGE=false` leaves Release PRs for a person to merge. `tests/release/test_release_pr_auto_merge.py`
  enforces it.

### 2.4 Artifacts, rehearsal and publishing

- Built once per cut: wheel, sdist, `core-requirements.txt` (hash-pinned), and `core-release.json` (manifest v2 for rc,
  stable and dev builds; alphas keep v1) recording all of them plus the release evidence.
- **Rehearsal** (`scripts/release/rehearse.py`), for rc and stable: install the built wheel in a clean environment;
  then, for each supported prior version, migrate a fresh tenant database with that version's own
  `agentflow-migrate-tenants`, populate it through that version's own API (`scripts/release/populate.py`), upgrade it
  with the candidate, compare every table's row count, have the candidate read every seeded object back, and check the
  previous version's `agentflow-serve` still reaches `/ready` on the new schema. A cut is **migration-risky** when that
  last check fails, an applied migration declares `backward_compatible = False`, or a table has fewer rows after the
  upgrade. Baselines are derived by Core itself: the last stable, the previous rc and the latest five published
  alphas/dev builds, plus the reference deployment's actual pin when the optional `REFERENCE_PIN_READ_TOKEN` secret
  is configured (see the header of `release-cut.yml`) and that pin is older than the candidate. The rehearsal
  downloads every baseline's assets before any database work and verifies each against its manifest hashes.
- **Full e2e suite:** Release cut calls `stack-e2e-full.yml` on the installed candidate wheel for rc and stable, and
  tags only if it passed (evidence `e2e: passed` with its summary link). Its `web smoke` job is advisory.
- **Evidence** (`scripts/release/evidence.py`): Release cut writes `release-evidence.json` into the annotated tag's
  message, which only the release App can create; the publisher copies it into the release, so a release carries
  proof bound to its exact bytes.
- Every install of a built release (`core-requirements.txt` plus the wheel) runs with `UV_NO_CONFIG=1`, because the
  workflows run in a checkout of `main`, which can be newer than the release: without it, uv applies `main`'s
  `[tool.uv]` `constraint-dependencies` to the release's pins. For the same reason, Release cut and Preview build run
  the installed-runtime check (`tests/package_runtime.py`) from the commit they built, not from the checkout.
  `tests/release/test_install_isolation.py` enforces both.
- Private releases are private GitHub Releases on the same line as public ones, never a second branch.
- PyPI Trusted Publishing and a public GHCR image are wired but gated by `PUBLIC_PUBLISHING_ENABLED` (default off) and a
  `pypi` environment.

### 2.5 Release identity and protections

- A dedicated GitHub App, `agentflow-release`, installed on this repository with `contents: write` (and
  `pull_requests: write` for Release PRs). Its key lives in a `release` environment restricted to `main` and
  `release/*`.
- Tag ruleset on `v*`: creation only by the App; update and deletion by nobody. `archive/*` tags are never updated or
  deleted.
- Branch ruleset on the default branch: PR required, required checks, no force-push, no deletion.
- Protections are code: `scripts/release/protection.py` prints the plan read-only and applies it with `--apply` (run by
  an admin).

## 3. What Core deliberately does not do

- No environment branches and no per-consumer Core branches. A consumer that needs a fix waits for, or asks for, a cut
  from `main`.
- No squashing of the migration chain before 1.0: consumers upgrade along it. A fresh baseline for new installs can
  come with 1.0, keeping the old chain for upgrades.
- No automatic production promotion of consumers. Consumers promote on their own release systems.

## 4. Cadence and ownership

- **Alpha / dev builds:** on demand through the cut workflow, as often as consumers need.
- **Release candidate:** daily, Monday to Friday at 13:00 UTC, from `main` head, while `DAILY_RC_ENABLED=true`;
  skipped when `main` has not changed since the last rc.
- **Stable:** automatic. **Auto promote** (`.github/workflows/auto-promote.yml`, every three hours on weekdays while
  `AUTO_PROMOTE_ENABLED=true`) promotes an rc once it has run for one working day on the reference deployment's
  dev-next. The day counts while dev-next runs the rc **or any later build that contains the rc's commit** (consumers
  keep adopting dev builds between rcs). It starts at the first successful dev-next deploy of such a build; a failed
  dev-next deploy, or a deploy of a build without the rc, starts it again. The reference deployment runs its full
  composed-app E2E suite after every dev-next deploy; the day also needs one passing suite, and a failed suite starts
  it again. The newest qualifying rc wins, so an rc that a newer one supersedes is skipped. Auto promote dispatches
  Release cut with `channel: stable` and links the latest of those rollouts as `soak_evidence`; Release cut's own
  check, rehearsal and full e2e still decide. A failed stable cut of an rc stops automatic promotion of that rc until
  the release owner deals with it, and turns each Auto promote run red, unless a newer rc is already on dev-next: that
  rc supersedes the failed one, so Auto promote waits for it without failing. Each rc's Release PR moves `main` to the
  next minor, so expect about one minor per working day while `0.x`. `scripts/release/auto_promote.py` documents the
  exact rules.
- **Stable promotion check** (`scripts/release/evidence.py promote`): refuses an rc without passed rehearsal and full
  e2e, or with less than one working day since it was published, or without a soak-evidence link; records the link and
  who promoted.
- **Patches:** as needed, main-first.
- **Support window:** the latest minor gets patches; the previous minor gets security fixes for 30 days.
- **Release owner:** a named Core maintainer, with a named backup, owns failed cuts and failed promotions and decides
  on rc blockers.

## 4a. Running a release

Everything goes through **Release cut** (`.github/workflows/release-cut.yml`). Every run first plans and prints the
version; `dry_run: true` stops after the build and rehearsal and creates nothing, which is how to check an rc or a
promotion before doing it.

| I want to | Dispatch Release cut on | Inputs |
|---|---|---|
| An on-demand build for a consumer | `main` | `channel: alpha` → `X.Y.ZaN` until the minor's first rc, then `X.Y.Z.devN` |
| A release candidate now (the daily one runs by itself while `DAILY_RC_ENABLED=true`) | `main` | `channel: rc` |
| Promote an rc to stable by hand (Auto promote does this by itself) | `main` (or the rc's `release/X.Y`) | `channel: stable`, `rc_tag: vX.Y.ZrcN`, `soak_evidence:` link to the reference deployment's dev-next rollout that ran it |
| A patch | `release/X.Y` | `channel: rc`, then promote it as above |

Pause or resume the daily rc with the repository variable `DAILY_RC_ENABLED`, and automatic promotion with
`AUTO_PROMOTE_ENABLED` (`true` runs it; anything else pauses). Auto promote reads the reference deployment's rollouts
with the secret `REFERENCE_DEV_NEXT_READ_TOKEN` (Actions and Contents read on `REFERENCE_ROLLOUT_REPOSITORY`, Actions
read on `REFERENCE_SUITE_REPOSITORY`). Dispatch it with `dry_run: true` (the default) to see what it would promote.

Admin prerequisites: the release App and its `RELEASE_APP_CLIENT_ID` / `RELEASE_APP_PRIVATE_KEY` in the `release`
environment (without them the cut fails before anything is created), and the rulesets from `protection.py --apply`.

**Releases from before a repository move.** Core has moved repository twice, and releases can't move with it. The
releases cut before the first move (`v0.3.0a1` to `v0.18.0rc2`, every stable among them) stay immutable and
downloadable in the archived `esconsulting-io/agentflow-legacy`; the ones cut between the two moves (`v0.18.0rc3`
onwards, until the second move) stay in `esconsulting-io/agentflow-interim`, which is the repository named
`esconsulting-io/agentflow` until the second move renames it. Their tags are not in this repository.
`release-history/legacy-releases.json` records each of them with the repository it lives in, its commit and its asset
sha256s, generated read-only by `scripts/release/legacy_ledger.py` from every source repository (its docstring gives
the `write` and `check` commands for before and after the second move). `next_version.py` counts the ledger as
released, so numbers continue above the last recorded release and a commit a recorded release shipped is not shipped
again in that channel; a recorded rc whose tag is not here cannot be promoted, so the first stable after a move
promotes a new rc. The rehearsal downloads each ledger baseline from the repository its entry names, falling back to
this repository while that name does not exist yet, and refuses any asset whose bytes differ from the ledger, so its
token (the release App's, for every repository the App is installed on) must read every repository the ledger names.
Never edit the ledger by hand. Regenerate it right before the second move, so it lists every release cut in this
repository until then.

**Patch releases.** After `X.Y.0` ships and a fix is needed before the next minor:

1. A person with write access creates `release/X.Y` from the stable tag: `git push origin vX.Y.0^{commit}:refs/heads/release/X.Y`
   (once per minor; branch creation is not restricted, and the tag rulesets are unchanged).
2. A PR into `release/X.Y` sets `pyproject.toml` (and `uv.lock`) to `X.Y.1`, along with the Core version pinned in
   `examples/hello_extension` (the pins `scripts/release/changelog.py` lists). Later patches bump again the same way.
3. The fix merges to `main` first, then a PR cherry-picks it onto `release/X.Y`. A fix that does not cherry-pick
   cleanly waits for the next minor.
4. Dispatch Release cut on `release/X.Y` with `channel: rc` (`X.Y.1rc1`), let it run on dev-next, then promote it.
   Its Release PR adds the notes to `main`'s `CHANGELOG.md` and leaves `main`'s version alone.

**Bumping the version.** `main` moves to the next minor automatically with the first rc's Release PR, which also
moves the Core pins in `examples/hello_extension` (that example must match a fresh `agentflow extension new`). A
bigger jump (say to `1.0.0`) is a human PR that edits `pyproject.toml`, the `agentflow-backend` entry in `uv.lock`
and those example pins.

---

## Appendix: packaging and the alpha publisher

### Package consumption

The `agentflow-backend` wheel includes the ASGI application, runtime content, Jinja skill templates, logging and
search configuration, core/catalog/extension migration modules, operational Python scripts, and the Python runner
source and sandbox SDK. `agentflow-serve` starts the installed API with its packaged logging configuration.
`agentflow-migrate-tenants` runs the existing tenant migration orchestrator, including configured extension lineages.
Configure database, Redis, authentication, service credentials, the SugarBun wheel and the Pyodide assets separately,
as for the source image. Database migrations are explicit operations, not an installation side effect.

```bash
# In a consumer environment, after installing an exact wheel version:
export AGENTFLOW_EXTENSION_MODULES=your_extension.module
agentflow-serve --host 0.0.0.0 --port 8000
```

The Package runtime workflow builds candidate distributions and installs the wheel into a clean environment
outside the checkout. It verifies startup/discovery, migration planning, templated skills, logging, sandbox assets
and the server command. It uploads CI artifacts, and does not publish a registry release or deploy a service.
Candidate artifacts are identified by their CI commit and file hash and are not stable-release evidence.

Extensions can consume the package through their own package environment. Source-based consumption remains
supported: the same workflow separately verifies startup/discovery from the checkout, the `agentflow_core.main:app` Uvicorn entry
point and the `alembic.ini` migration lineage. Registry access is not required by the source path.

### Tagged packages

The publisher (`alpha-release.yml`) uses GitHub Release assets. Consumers download a wheel and its dependency
snapshot with GitHub authentication, then install the wheel with uv. This is package distribution, with a download
step instead of a Python registry. No Core fork or source checkout is needed in a consumer build.

Before activation, a repository administrator must enable **immutable releases** and set the repository variable
`CORE_ALPHA_RELEASES_ENABLED=true`. No token with administration permissions is required by the workflow. While the
repository is private, a consumer needs read access to its contents/releases through a GitHub App token or
fine-grained token. Keep that token in CI secrets or the developer's credential store. Nothing in a running container
needs it.

The release source is the current head of `main` (or a `release/X.Y` branch), cut by the Release cut workflow
(see [Releases](../AGENTS.md#releases)). The workflow checks the source head when it builds and again at publication.
The release contains the installed-runtime wheel, `core-requirements.txt` and `core-release.json`, including source
provenance and asset hashes. Published assets and the tag are locked by GitHub. Existing releases are never
overwritten; failed drafts are left for inspection, and retries use a new tag. Consumers reject mutable releases.
Never move or reuse a release tag.

The retained bridge revision `0374_shared_alpha` and the planner in `migrations/reconciled_history.py` keep upgrades
from either historical development line working.

Pull requests run the same build/install smoke with an **unpublished** sample version. To reproduce a build locally:

```bash
python scripts/build_alpha.py --tag v0.3.0a1 --commit HEAD --output /tmp/core-alpha-candidate
```

The output must be an empty directory. These local files are QA candidates, not a published release.
