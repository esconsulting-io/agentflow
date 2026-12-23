# Releasing AgentFlow Core

Status: stages 0 and 1 are **live** (2026-12-02); stage 3's machinery is merged and waits for its first rc (see
"Stage 3" below). Section 6 lists the decisions that need a human; where a default is marked **(default)**, the plan
proceeds with it unless someone overrides it. Section 4a is the operating procedure.

Evidence for every claim about today's state is in the 2026-11-30 audit (`release-process.md` and `core.md` in the
ES open-source audit folder). This document is the plan.

---

## 1. Primer: what exists today

### 1.1 The pieces

- **Core** is this repo (`esconsulting-io/agentflow`, private). It ships as one Python wheel, `agentflow-backend`.
- **Extensions** are private per-customer repos that install Core and add their own agents, tools and migrations:
  - Syncly: `SynclyUS/agentflow-extensions`
  - Honeycomb (ES's own deployment): `esconsulting-io/honeycomb-agentflow-extensions`
  - Xplor: `xplor/xcs-ai-agentflow-extensions`
- Each extension repo builds its own Docker image (Core + extension) and deploys it to its own environments.

### 1.2 How a "release" happens today

```text
 PR merges ──► alpha/shared  (unprotected branch, the real development line)
                    │
   a person or agent picks an unused number N by hand
                    │
          git tag v0.3.0aN && git push        ◄── the whole "release" decision
                    │
     alpha-release.yml builds the wheel, smoke-tests it, publishes an
     immutable *private* GitHub prerelease (wheel + requirements + core-release.json)
                    │
   ┌────────────────┴──────────────────┐
 Syncly bumps agentflow-package.lock   Honeycomb bumps its lock
 (merge = deploy to dev-next)          (on its own schedule)

 Meanwhile: main ──► hand-pushed mirror ──► Xplor deploys mirror main (no version at all)
```

There have been 196 of these tags in 30 days. The procedure lives in two agent skills
(`agentflow-alpha-release` in the Syncly plugin, `syncly-core-alpha-release` in Syncly's extension repo), not in code.

### 1.3 The branches

| Branch | What it is | State |
|---|---|---|
| `main` | Default branch, protected | Stale since 2026-11-24. Migration head `0271`. 65 open PRs still target it. Only Xplor consumes it. |
| `alpha/shared` | Where almost all PRs merge; every alpha is tagged here | **Unprotected.** 2,647 commits ahead of `main`, 21 behind. Migration head `0394`. Has the open-source cleanup. |
| `integration/syncly-2026-11` | Old Syncly line | Folded into `alpha/shared` (8 commits remain, all squash-duplicates). Still receives PRs. |
| `alpha/0.3.0a120`, `codex/release-*`, `release/a186-ci-base` | Old Honeycomb line and ad-hoc release branches | Should be archived. |

`alpha/shared` exists because Syncly and Honeycomb each had their own Core line and their migrations diverged
(300 same-path migration files with different bytes). Reconciling them needed a migration bridge (`0374_shared_alpha`),
a review of every pair, and a `shared-alpha-reconciliation.yml` checker that ran on almost every release (retired
after the 2026-12-02 branch swap; the review evidence now lives in `esconsulting-io/agentflow-internal`).

### 1.4 What is wrong, in order of how much it hurts

1. **The default branch is not the product.** Anyone cloning `main` (including a future open-source user) gets a line
   that is 2,647 commits and 123 migrations behind what ships. Xplor deploys that stale line.
2. **Anyone with write access can make a release.** The release branch has no protection and there are no tag
   rules. A pushed `v*a*` tag becomes an immutable release. Two tags (`a92`, `a94`) are the same commit.
3. **Version numbers are picked by hand, mostly by agents.** `pyproject.toml` says `0.2.0` while users run
   `0.3.0a196`. There is no path from alpha to a stable version, so "alpha" means nothing.
4. **No release notes.** The GitHub Release body is boilerplate; what changed is reconstructed by hand in each
   consumer's adoption doc.
5. **Consumers drift.** Syncly is on a196, Honeycomb on a193, Xplor on an unversioned `main` mirror at migration 0271.
   Nothing structural stops a new per-customer branch from diverging migrations again.
6. **Broken automation.** Every `main` push since about 2026-11-10 fails its ES dev deploy dispatch (agentflow-infra
   now requires a Honeycomb composition digest, which Core cannot provide). Provider Catalog Contract fails daily.
   The frozen `SynclyUS/agentflow` fork fails a scheduled job every day.
7. **Nothing an outsider can install.** Private repo, private release assets, proprietary licence, no PyPI, no image.

### 1.5 What Syncly already solved

Syncly's numbered releases (`SynclyUS/infrastructure` `releases/README.md`, infrastructure#181, merged 2026-11-27)
solved items 2–3 for the Syncly app. The parts that carry over:

- A **release GitHub App** is the only identity allowed to create release tags. Tag rulesets block anyone from moving
  or deleting them. Failed numbers are used up, never reused.
- A **workflow** reserves the number and tags the exact SHA. Nobody types a version.
- **Build once, promote by digest.** The immutable GitHub Release carries a machine-readable manifest of exact bytes.
- **Rehearsal evidence** bound to those bytes before promotion; **migration-risk classification** before rollback.
- **Main-first hotfixes**: a fix lands on `main`, then is cherry-picked onto the released line as a point release.
- **Staged activation** with written qualification evidence before each stage.

What does not carry over: one system-wide release number (a library needs per-package semver), no changelog, no
public registry, and Syncly's AWS and environment specifics.

---

## 2. Target state

```text
 PR merges ──► main  (protected, required checks, the only development line)
                 │
        Release cut workflow  (manual dispatch now, scheduled later)
          • allocates the next version itself      • refuses a SHA that already has a release
          • builds wheel + sdist + image once      • rehearses: clean install + migration upgrades
          • release App creates the tag            • notes generated from merged PRs
                 │
      immutable GitHub Release + manifest (wheel, sdist, requirements, image digest, evidence)
                 │                                   └── later, behind a flag: PyPI + public GHCR
   consumers pin an exact version + hash; merging the pin deploys their dev environment
```

### 2.1 Versions

- One source of truth: `[project].version` in `pyproject.toml` holds the **next release** (`0.3.0`).
  The cut workflow stamps the pre-release suffix into the build copy only, as `build_alpha.py` does today.
  A stable cut requires the build version to equal `pyproject.toml` exactly.
- PEP 440 channels, in order:

  | Channel | Form | Who uses it | Cut by |
  |---|---|---|---|
  | alpha (until 0.3.0) | `0.3.0aN` | Syncly / Honeycomb fast iteration, as today | workflow, on demand |
  | dev (after 0.3.0) | `0.4.0.devN` | Same, private channel only | workflow, on demand |
  | release candidate | `0.3.0rcN` | Consumers' dev environments, then public | workflow, daily (Mon–Fri) |
  | stable | `0.3.0`, patches `0.3.1` | Production and public users | promotion of a qualified rc |

  The `aN` stream continues only until `0.3.0rc1`. Switching straight to `.devN` now would sort *below* `0.3.0a196`
  under PEP 440, so dev builds start on the next minor line. The rc's commit is the candidate, and `main` moves on
  to the next minor when the rc's Release PR merges (2.3), so on-demand builds become `0.4.0.devN` right after
  `0.3.0rc1`, not only after `0.3.0` ships. Until that PR merges, `main` cannot cut on demand (only another rc).
- A **stable** release is a promotion: the tag `X.Y.Z` goes on the exact commit of a qualified rc, so the stable
  version always equals `pyproject.toml` at that commit. Nothing is rebuilt from a different commit.
- Bumping the minor (beyond the automatic one) or the major is a human PR to `pyproject.toml` and `uv.lock`.
- **Patches** are main-first: the fix merges to `main`, then a PR cherry-picks it onto `release/X.Y`, and Release cut
  runs on that branch to cut `X.Y.Z+1rcN` and promote it (section 4a). A conflicting fix waits for the next minor.
- Numbers come from tags already in the repo (`max + 1`). A failed cut keeps its tag and draft release; the next attempt
  gets a new number.
- **Previews (experiments).** Hand-tagged alphas used to double as the way to try out a long-running branch. That
  moves to a preview build: any branch, any time, versioned `X.Y.Z.devN+g<sha>`. The `+g<sha>` local version means
  PyPI rejects it, so a preview can never be published by accident, and it creates no tag. Its manifest records
  whether the branch adds migrations that are not on `main`. A preview can go anywhere except production, including a
  consumer's own `main` and dev environment. Two hard rules: a preview with off-`main` migrations never runs against a
  shared database (it would leave the schema somewhere no release can upgrade from), and a production release never
  pins a preview. Preview artifacts expire with CI retention (about 90 days) and are not rollback targets.

### 2.2 Compatibility policy (published with the first rc)

Published as [`docs/compatibility.md`](compatibility.md). In short:

- **HTTP API:** additive changes in a minor; removals only after one minor of deprecation (the API-contract workflows
  already detect breaking changes on PRs).
- **Extension contract:** while Core is `0.x`, only `framework.extensions` is supported, and a minor may break the
  rest. `EXTENSION_API_VERSION` bumps on any breaking change to it. 1.0 requires a declared extension surface
  (audit finding E-1) and the `agentflow_core` import name (E-2, decision D9).
- **Migrations:** supported upgrades are from the previous two minors and every version a known consumer pins.
  Downgrades are refused. The runtime's readiness check accepts a newer schema so that rollback stays possible;
  rollback means redeploying the previous image on the new schema, which the rehearsal checks (stage 3).

### 2.3 Release notes

- Every cut generates notes from the PRs merged since the previous release of the same channel, grouped by label
  (`.github/release.yml` categories), and puts them in the GitHub Release body. No fragments, no new tool: about half
  of PR titles are conventional commits, so commit-message parsing (release-please) would miss half.
- For an rc or stable cut, the workflow also opens a "Release X.Y.Z" PR that writes that section into `CHANGELOG.md`
  (flagged **migration-risky** when the rehearsal says so) and, the first time a base is cut, moves `main`'s
  `pyproject.toml` to the next minor. The stable tag is not cut from that PR: it promotes the rc's commit, and its
  Release PR records the notes afterwards.
- The Release PR merges itself once the required checks pass (GitHub auto-merge, enabled by the release App). Left
  open, it blocks on-demand builds, because the base already has an rc, and later Release PRs pile up behind it (0.10.0
  reached rc18 that way, 2026-12-08 to 12-14). `RELEASE_PR_AUTO_MERGE=false` leaves Release PRs for a person to merge.
  `tests/release/test_release_pr_auto_merge.py` enforces it.

### 2.4 Artifacts and publishing

- Built once per cut: wheel, sdist, `core-requirements.txt` (hash-pinned), a multi-arch image (`linux/amd64`,
  `linux/arm64`) pushed to GHCR **by digest**, and `core-release.json` v2 recording all of them plus rehearsal evidence.
- Every install of a built release (`core-requirements.txt` plus the wheel) runs with `UV_NO_CONFIG=1`. The workflows
  run in a checkout of `main`, which can be newer than the release: without it, uv applies `main`'s `[tool.uv]`
  `constraint-dependencies` to the release's pins, and a CVE floor added after an rc was cut makes that rc's stable cut
  unresolvable (as happened to the stable cut of v0.10.0rc8). `tests/release/test_install_isolation.py` enforces it.
- For the same reason, Release cut and Preview build run the installed-runtime check (`tests/package_runtime.py`) from
  the commit they built, not from the checkout: `main`'s copy can import modules an older rc does not have (as happened
  to the stable cut of v0.10.0rc18). The same test enforces it.
- While the repo is private, everything stays in private GitHub Releases and a private GHCR package. That *is* the
  private channel; it is the same line as public, never a second branch.
- PyPI Trusted Publishing and a public GHCR image are wired but gated by `PUBLIC_PUBLISHING_ENABLED` (default off)
  and a `pypi` environment, until the open-source go-ahead.

### 2.5 Release identity and protections

- A dedicated GitHub App, `agentflow-release` in `esconsulting-io` (Syncly's App belongs to another org), installed
  on this repo with `contents: write`. Its key lives in a `release` environment restricted to `main` and `release/*`.
- Tag ruleset on `v*`: creation only by the App; update and deletion by nobody.
- Branch ruleset on the release branch: PR required, required checks (lint, typecheck, unit, db shards, package
  runtime), no force-push, no deletion.
- Protections are code: `scripts/release/protection.py` prints the plan read-only and applies it with `--apply`
  (run by an admin), as Syncly's `bootstrap_release_protection` does.

---

## 3. Staged rollout

Each stage is a few small PRs. A stage starts only when the previous one's qualification evidence is written down
in this file. Syncly and Honeycomb keep shipping daily throughout.

### Stage 0: one branch (agreed 2026-11-30; runs after stage 1)

Tobi and Alec agreed that `alpha/shared` becomes `main` and the old `main` is archived. Xplor's work on `main` is
finished and Justin approved breaking changes to `main`, so nothing waits on Xplor. Old `main` was tested more (by
hand, for Xplor), but building a suite on a branch that no longer ships means never converging, so the e2e tests go on
the new `main` instead (stage 2).

Since #2667 the publisher itself enforces the shared line: `alpha-release.yml` and `build_alpha.py --shared-release`
publish only the current `refs/heads/alpha/shared` head. A rename would make every publish fail, so the switch is one
reviewed **transition PR**, as #2667's retirement rule requires. It changes the publisher's allowed source, the
protections and the release instructions together, and records:

- the exact wheel version and hashes Syncly and Honeycomb have adopted, and the commits that adopted them;
- the migration heads their supported installations actually reached;
- that the new `main` head is the same commit as the last `alpha/shared` head and contains both adopted releases (the
  rename moves no code, so there is nothing to reconcile beyond proving that);
- a populated upgrade from each adopted baseline to that head on a disposable database;
- the rollback pins (each consumer's current pin).

| Step | Change | Rollback |
|---|---|---|
| 0.1 | Done (#2674): `publish-image.yml` is manual-only, so merges to the new `main` cannot build an ECR dev image or dispatch an ES dev deploy of `0394` code onto a `0271` database. | Revert. |
| 0.2 | Freeze the Xplor mirror (no manual pushes), so Xplor stays on its current `main` and does not jump 123 migrations. | Not needed. |
| 0.3 | Transition PR (above): `refs/heads/alpha/shared` → `refs/heads/main` in `alpha-release.yml`, `build_alpha.py`, Release cut and Preview build; `AGENTS.md` and `.cursor` rules say `main`; branch-name rulesets on `alpha/shared` move to `~DEFAULT_BRANCH` in `scripts/release/protection.py`. Releases pause from its merge until 0.4 is done. | Revert before 0.4. |
| 0.4 | Admin, immediately after 0.3 merges: tag old `main`'s tip `archive/main-2026-11`; rename `main` → `legacy/main-2026-11`; rename `alpha/shared` → `main` and make it the default. GitHub retargets open PRs: those on old `main` move to `legacy/` and get triaged; those on `alpha/shared` move to `main`. The `~DEFAULT_BRANCH` ruleset (PR, 1 approval, no force-push) now protects the real line. | Rename back and revert 0.3. The archive tag never moves. |
| 0.5 | Heads-up to PR authors and agents: local `alpha/shared` checkouts run `git branch -u origin/main`. | Not needed. |

Consumers are unaffected: Syncly and Honeycomb pin release tags (`v0.3.0aN`), not a branch, and tags do not move on a
rename.

**Status 2026-12-02:** 0.1 done (#2674). 0.2 done: Alec stopped pushing old `main` to the Xplor mirror, which stays
at `25ef3a6d8` (migration `0271`). Old `main`'s last fixes (#2547, #2678, #2679, #2682) are forward-ported in #2702;
#2680 is dropped because #2421 deleted the code it patched. 0.3 is the transition PR that carries this status.

**Qualified when:** the first alpha cut from the new `main` is adopted by Syncly, and no PR merges into
`legacy/main-2026-11`.

### Stage 1: stop picking numbers by hand (no consumer change)

Base branch: `alpha/shared`, the release line today. These PRs land before the stage 0 transition; 0.3 then
switches what they name from `alpha/shared` to `main`.

| PR | Change | Rollback |
|---|---|---|
| 1.1 | This document. | Revert. |
| 1.2 | `pyproject.toml` → `0.3.0` (+ `uv.lock`). `build_alpha.py` rejects a tag whose base differs from `pyproject.toml`. `scripts/release/next_version.py` computes the next number from tags and refuses a SHA that already has one. | Revert; tags are unaffected. |
| 1.3 | `release-cut.yml` (manual dispatch, input: SHA, default branch head). Allocates the number, runs the existing build/install smoke, then the release App creates the tag, which runs the unchanged `alpha-release.yml`. Publishing switches its body to generated notes. Fails closed if the App secrets are missing. | Hand tags keep working until 1.4 is applied. |
| 1.4 | `scripts/release/protection.py` with the tag rulesets (`v*` created only by the App; `v*` and `archive/*` never updated or deleted) and branch rules; plan mode only in CI. | An admin deletes the rulesets. |
| 1.6 | The release procedure in Core's `AGENTS.md`, the Syncly plugin skill `agentflow-alpha-release` and the extension skill `syncly-core-alpha-release` say "dispatch Release cut" instead of "choose aN and push a tag", and "`main`" instead of "`alpha/shared`". | Revert. |
| 1.7 | Preview build workflow: a wheel from any branch, versioned `X.Y.Z.devN+g<sha>`, for experiments (see 2.1). Lands before 1.4 is applied, so nobody loses a way to experiment. | Revert. |

There is no 1.5 any more: the failing Provider Catalog Contract job is a scheduled workflow that exists only on old
`main`, and scheduled workflows run only from the default branch, so it stops by itself at the swap.

Admin steps after merge: create the App, create the `release` environment, run `protection.py --apply` (only after
1.7 has merged).

**Qualified when:** three consecutive alphas are cut by the workflow and adopted by Syncly; a test tag pushed by a
person is rejected by the ruleset; a second cut of an already-released SHA is refused.

**Status 2026-12-02:** the App, the `release` environment and the tag rulesets are live. #2703 registered Release cut
on `alpha/shared` (dispatch needs a registered workflow) and #2704 made the App push the tag with git, because a tag
created through the API did not start publication: `v0.3.0a213` is that tag, with no release, and the number is
skipped. `v0.3.0a214` (`2a12267b0`) is the first workflow cut, published and pinned by Syncly. Hand-tag rejection and
the duplicate-cut refusal are not yet exercised.

### Stage 2: e2e tests on `main`, and cleanup

Runs alongside stage 1.

1. **E2e suite on `main`.** Today CI runs no e2e tests. `main` has 15 under `tests/e2e/` (tools, agents, a smoke
   test), not wired into CI. Grow a black-box suite that talks to a running server over the HTTP API, starting with the
   flows Xplor tested by hand on old `main` (Alec to list them), then the core flows: auth, conversations and
   streaming, tools, KB/files, memory, approvals. Run it in CI on every PR to `main`, and on every release cut
   before the tag is created.

   **Status:** Bugspray is the per-PR e2e gate: its `registered suites` check selects and dispatches the registered
   suites (`.bugspray/suites.json`, including the stack suite in `tests/stack_e2e/`) for every PR to `main`, and a
   PR check fails if any e2e module belongs to no suite. A reusable full-suite workflow
   (`stack-e2e-full.yml`) lets the release cut run it against the built wheel. A nightly real-provider lane
   (`stack-e2e-live.yml`) covers what scripted models can't. `tests/stack_e2e/README.md` says what each lane proves.
2. **Main-only commits.** Old `main` has 20 commits with no patch-equivalent on the new `main` (`git cherry`; mostly
   Xplor ports and approval-timeline fixes). Review them once and forward-port anything that is a real fix rather than
   Xplor-only.
3. **Branch cleanup.** Point CI triggers at `main` only; archive `integration/syncly-2026-11`, `alpha/0.3.0a120`,
   `codex/release-*`, `release/a186-ci-base` as tags and delete the branches. `shared-alpha-reconciliation.yml`
   is retired; its baselines predated the convergence.

**Qualified when:** the e2e suite is a required check on `main` and covers the Xplor flow list, and no PR merges
into a base other than `main` (or a `release/X.Y` branch later) for a week.

### Stage 3: real versions, rehearsal and notes

- rc and stable channels; release PRs that write `CHANGELOG.md`; `release/X.Y` patch branches.
- Rehearsal job: install the built wheel in a clean environment, then on a disposable Postgres upgrade from each
  supported prior version (last stable, each consumer's pin) to the candidate; then run the package runtime smoke and
  check the previous version still starts on the new schema (or the cut is marked migration-risky).
- Manifest v2 with sdist, image digest and rehearsal evidence; GHCR multi-arch image built once.
- Publish the compatibility policy (section 2.2).

**Qualified when:** `0.3.0rc1` is cut, rehearsed and running on Syncly dev-next and Honeycomb dev, then `0.3.0` is
promoted from a qualified rc. (Honeycomb is not a priority; Syncly dev-next alone qualifies.)

**Status 2026-12-02:** merged and waiting for its first rc.

| Piece | State |
|---|---|
| Channels: `alpha` (`aN`, then `.devN`), `rc`, `stable` by promotion; `release/X.Y` refs accepted | Merged (`scripts/release/next_version.py`, `release-cut.yml`) |
| Daily rc, Monday to Friday 13:00 UTC, skipped when `main` has not changed since the last rc (weekly until 2026-12-04) | Merged; runs while `DAILY_RC_ENABLED=true` |
| Stable promotion: refuses an rc without passed rehearsal and full e2e, or with less than one working day since it was published; records the Syncly dev-next link and who promoted | Merged (`scripts/release/evidence.py promote`) |
| Release PRs into `CHANGELOG.md` (and the next-minor bump) | Merged (`scripts/release/changelog.py`). Opened with the release App token if the App has Pull requests: write, and then merges itself once the required checks pass; else opened with the workflow token (close and reopen to start CI, then merge by hand) |
| Rehearsal (clean install; upgrades from last stable, previous rc and Syncly's pin; previous version starts on the new schema, else migration-risky) | Merged (`scripts/release/rehearse.py`): each baseline's published wheel migrates a fresh tenant database with `agentflow-migrate-tenants`; the baseline's own `agentflow-serve` then populates it through its API (`scripts/release/populate.py`: three users, custom agents, conversations with real chat turns answered by the scripted provider, memories, MCP servers, a skill, wiki pages, settings, an evaluation question set, budget and usage rows, and a file-backed knowledge base ingested by its own job plus an attachment on LocalStack S3); the candidate upgrades that populated database, every table's row count is compared, the candidate's server must read every seeded object back (else the rehearsal fails), then the baseline's `agentflow-serve` must reach `/ready`. The seeded counts are in the evidence and the release notes. Migration-risky also when an applied migration declares `backward_compatible = False`, or a table has fewer rows after the upgrade. Baselines are derived by Core itself: the last stable, the previous rc and the latest five published alphas/dev builds (which cover any pin Syncly's auto-pin bot keeps near the head); Syncly's actual pin is added when the optional `SYNCLY_PIN_READ_TOKEN` exists (decided by Tobi 2026-12-03) |
| Full e2e suite before tagging | Wired: Release cut calls `stack-e2e-full.yml` on the installed candidate wheel for rc and stable, and tags only if it passed (evidence `e2e: passed` with its summary link). Its `web smoke` job shows whether the `web/` container works against the candidate's commit, but never blocks the tag |
| Manifest v2 (sdist, channel, source branch, evidence) | Merged for rc, stable and dev builds; alphas stay v1 for consumers. Syncly's `fetch-core-release.py` must accept v2 and the new version forms before it can pin them |
| GHCR multi-arch image | Not started; proposed as a follow-up (stage 4 needs it) |
| Compatibility policy | Published: [`docs/compatibility.md`](compatibility.md) |

Admin steps: the `release` environment allows `main` and `release/*` (done 2026-12-03). Still open: an org owner
accepts the App's new Pull requests: write permission on the esconsulting-io installation; until then Release PRs
are opened with the workflow token (close and reopen one to start CI, then merge it by hand) and cannot merge
themselves. `SYNCLY_PIN_READ_TOKEN` is optional.

### Stage 4: consumers on versions

- Syncly and Honeycomb pin an exact version **and hash** in `agentflow-package.lock`; merging the pin still deploys
  dev. Their image build pulls Core's GHCR image by digest instead of rebuilding Core.
- Syncly's numbered-release manifest records the Core version and digest from the pin instead of "whatever runs on
  dev-next" (change in `SynclyUS/infrastructure`).
- Xplor: move from the mirror to a package pin. Path: freeze at `0271`, rehearse `0271 → current` with Xplor's
  extension migrations on a copy of Xplor dev data, then pin the first rc that passes. Needs an Xplor owner.
- Retire the frozen `SynclyUS/agentflow` fork, Syncly's `agentflow-source.lock` and the source-mode code path, and
  the `xplor/xcs-ai-agentflow` mirror.

#### Automatic Syncly pin PRs (added 2026-12-02)

Nobody opens Syncly's pin PR by hand any more. The flow is: Release cut, then a bot PR in Syncly, then a person
merges it, which deploys Syncly dev-next.

- **Where it runs.** On the Syncly side, so Core holds no credential into SynclyUS:
  `SynclyUS/agentflow-extensions/.github/workflows/core-pin.yml` polls this repo's releases every 15 minutes (it can
  also be dispatched, or sent a `repository_dispatch` of type `core-release-published`). It reads Core with the
  extensions `dev` environment's read-only `AGENTFLOW_PACKAGE_TOKEN`, and writes the PR with the `syncly-core-pin`
  App (SynclyUS, Contents and Pull requests write, installed on that repo only), so the PR runs Syncly's required
  CI.
- **What it does.** It takes the newest published, immutable release on the allowed channels that is newer than
  `agentflow-package.lock`, checks `core-release.json` against the tag and the asset hashes, and keeps **one** PR,
  `Adopt Core <version>`, on branch `bot/core-pin`. A newer release updates that PR in place. If Syncly `main`
  already pins that version or a newer one, it does nothing. The PR body has old and new version and SHA, wheel and
  requirements hashes, links to the release, cut run and publish run, the PRs from the release notes in between, and
  a warning listing any changed file under `migrations/`.
- **Compatibility.** The gate is Syncly's existing required check, **Verify composed image**, run against the real
  published package. A red bot PR waits for a person: push extension fixes to `bot/core-pin` (a newer release keeps
  them), or open a separate PR. The bot never merges, because merging deploys dev-next.
- **Turn it off.** Set repository variable `CORE_PIN_ENABLED=false` in `SynclyUS/agentflow-extensions`. Removing the
  App installation also stops it, at its PR-writing step.
- **Only rc/stable later.** Set `CORE_PIN_CHANNELS=rc,stable` (default `alpha`; `dev` is also accepted). Syncly's
  `fetch-core-release.py` and `resolve-core-distribution.py` must accept those version forms first.
- **Honeycomb.** Not wired. To add it, copy the workflow and `.github/scripts/core_pin.py` into
  `esconsulting-io/honeycomb-agentflow-extensions`. Its writer can be an esconsulting-io App, because that repo is in
  the same org as Core.

**Qualified when:** all three consumers pin a version from `main`, and no consumer deploys Core from source.

### Stage 5: public publishing (behind the flag, waits for the open-source go-ahead)

- PyPI Trusted Publishing and public GHCR, enabled by `PUBLIC_PUBLISHING_ENABLED=true` in the `pypi` environment.
- Depends on the open-source track: if the public repo is a fresh squashed repo (audit D-1), these workflows move
  there and this repo becomes the private upstream or is archived. Licence, history and customer-content cleanup are
  that track's work, not this one's.

### Stage 6: the rest of the family (proposal only)

- JS packages (TS SDK, Acorn): changesets, one version stream each, publish to npmjs with provenance (GitHub
  Packages needs auth even for public packages). Retire the SDK's `3.0.0-syncly-integration.N` and `alpha.<run-id>`
  streams.
- Python SDK and SugarBun: the same cut workflow pattern; SugarBun already does most of it.
- A compatibility matrix (Core ↔ SDKs ↔ Acorn ↔ SugarBun) published with each Core minor.

---

## 4. Cadence and ownership (default)

- **Alpha / dev builds:** on demand through the cut workflow, as often as consumers need (today about 6 a day).
- **Release candidate:** daily, Monday to Friday at 13:00 UTC, from `main` head (decided 2026-12-04: ship every day).
- **Stable:** automatic. **Auto promote** (`.github/workflows/auto-promote.yml`, every three hours on weekdays while
  `AUTO_PROMOTE_ENABLED=true`) promotes an rc once it has run for one working day on Syncly dev-next (decided
  2026-12-05). The day counts while dev-next runs the rc **or any later build that contains the rc's commit**
  (consumers keep adopting dev builds between rcs). It starts at the first successful dev-next deploy of such a build;
  a failed dev-next deploy, or a deploy of a build without the rc, starts it again. Syncly runs its full composed-app
  Dev Next E2E suite after every dev-next deploy (`SynclyUS/infrastructure` `dev-next-e2e.yml`); the day also needs one
  passing suite, and a failed suite starts it again (decided 2026-12-15). `SYNCLY_DEV_NEXT_READ_TOKEN` therefore also
  needs Actions read on `SynclyUS/infrastructure`. The newest qualifying rc wins, so an
  rc that a newer one supersedes is skipped. Auto promote dispatches Release cut with `channel: stable` and links the
  latest of those rollouts as `soak_evidence`; Release cut's own check, rehearsal and full e2e still decide. A failed
  stable cut of an rc stops automatic promotion of that rc until the release owner deals with it, and turns each Auto
  promote run red, unless a newer rc is already on dev-next: that rc supersedes the failed one, so Auto promote waits
  for it without failing. Each rc's Release
  PR moves `main` to the next minor, so expect about one minor per working day while `0.x`.
- **Patches:** as needed, main-first.
- **Support window:** the latest minor gets patches; the previous minor gets security fixes for 30 days.
- **Release owner:** owns failed cuts and failed promotions and decides on rc blockers. Proposed: Ghvstcode
  (Tobi), with a named backup.

## 4a. Running a release

The migration rehearsal downloads all published baseline assets before starting database work. Each baseline still
verifies its manifest hashes before installation, and a staging failure remains a failed baseline in the report.
This keeps long upgrade rehearsals independent of later GitHub API quota exhaustion.

Everything goes through **Release cut** (`.github/workflows/release-cut.yml`). Every run first plans and prints the
version; `dry_run: true` stops after the build and rehearsal and creates nothing, which is how to check an rc or a
promotion before doing it.

| I want to | Dispatch Release cut on | Inputs |
|---|---|---|
| An on-demand build for a consumer | `main` | `channel: alpha` → `0.3.0aN` until `0.3.0rc1`, then `X.Y.Z.devN` |
| A release candidate now (the daily one runs by itself while `DAILY_RC_ENABLED=true`) | `main` | `channel: rc` |
| Promote an rc to stable by hand (Auto promote does this by itself) | `main` (or the rc's `release/X.Y`) | `channel: stable`, `rc_tag: v0.3.0rc1`, `soak_evidence:` link to the Syncly dev-next rollout that ran it |
| A patch | `release/X.Y` | `channel: rc`, then promote it as above |

Pause or resume the daily rc with the repository variable `DAILY_RC_ENABLED`, and automatic promotion with
`AUTO_PROMOTE_ENABLED` (`true` runs it; anything else pauses). Auto promote reads Syncly's rollouts with the secret
`SYNCLY_DEV_NEXT_READ_TOKEN` (Actions and Contents read on `SynclyUS/agentflow-extensions`, Actions read on
`SynclyUS/infrastructure`). Dispatch it with
`dry_run: true` (the default) to see what it would promote.

**Releases from before the repository move.** Core moved to a repository with a clean history; the releases cut
before the move (`v0.3.0a1` to `v0.18.0rc2`) stay immutable and downloadable in the archived
`esconsulting-io/agentflow-legacy`, and their tags are not in this repository. `release-history/legacy-releases.json`
records each of them with its commit and asset sha256s, generated read-only by `scripts/release/legacy_ledger.py`
(`check --source esconsulting-io/agentflow-legacy` confirms it still matches). `next_version.py` counts the ledger as
released, so numbers continue above the last legacy release and a commit a legacy release shipped is not shipped again
in that channel; a legacy rc cannot be promoted here, so the first stable after the move promotes a new rc. The
rehearsal downloads ledger baselines from the legacy repository and refuses any asset whose bytes differ from the
ledger, so its token (the release App's, for every repository the App is installed on) must read both repositories.
Never edit the ledger by hand.

**Patch releases.** After `X.Y.0` ships and a fix is needed before the next minor:

1. A person with write access creates `release/X.Y` from the stable tag: `git push origin vX.Y.0^{commit}:refs/heads/release/X.Y`
   (once per minor; branch creation is not restricted, and the tag rulesets are unchanged).
2. A PR into `release/X.Y` sets `pyproject.toml` (and `uv.lock`) to `X.Y.1`. Later patches bump again the same way.
3. The fix merges to `main` first, then a PR cherry-picks it onto `release/X.Y`. A fix that does not cherry-pick
   cleanly waits for the next minor.
4. Dispatch Release cut on `release/X.Y` with `channel: rc` (`X.Y.1rc1`), let it run on dev-next, then promote it.
   Its Release PR adds the notes to `main`'s `CHANGELOG.md` and leaves `main`'s version alone.

**Bumping the version.** `main` moves to the next minor automatically with the first rc's Release PR. A bigger jump
(say to `1.0.0`) is a human PR that edits `pyproject.toml` and the `agentflow-backend` entry in `uv.lock`.

## 5. What we are deliberately not doing

- No environment branches, and no per-consumer Core branches, ever again. A consumer that needs a fix waits for, or
  asks for, a cut from `main`.
- No squashing of the migration chain before the first public release **(default)**: Syncly, Honeycomb and Xplor all
  upgrade along it. A fresh baseline for new installs can come with 1.0, keeping the old chain for upgrades.
- No automatic production promotion. Consumers promote on their own release systems.

## 6. Decisions

| # | Decision | Default in this plan | Why | Needs |
|---|---|---|---|---|
| D1 | How `alpha/shared` becomes `main` | **Agreed 2026-11-30 (Tobi, Alec):** swap now (stage 0): archive tag on old `main`, rename both branches; e2e tests are built on the new `main` | Reversible, keeps history, GitHub retargets PRs | Admin + heads-up to PR authors; Justin approved breaking changes to `main` for Xplor |
| D2 | First non-alpha version | `0.3.0` via `0.3.0rcN` | Continues today's numbers; `0.x` because the extension surface is not yet a contract | Release owner sign-off |
| D3 | Squash the migration baseline | No, not before 1.0 | Every consumer upgrades along the chain | Confirm |
| D4 | PyPI / npm names and scopes | Keep `agentflow-backend` (free on PyPI; `agentflow` is taken). public npm clients use `@es-agentflow` | No consumer churn | Legacy GitHub Packages use `@useagentflow` |
| D5 | Cadence and release owner | **Decided 2026-12-02:** owner Tobi (Ghvstcode), backup Alec; cadence per section 4 | Matches consumer adoption speed | — |
| D6 | ES dev auto-deploy from `main` | **Decided 2026-12-02:** remove the dispatch; Honeycomb does not need it | It cannot succeed under agentflow-infra's composition rule | — |
| D7 | Private pre-releases | Private GitHub Releases on the same line | One line, no second branch | Confirm |
| D8 | Xplor migration owner | Not needed while Xplor stays frozen on the mirror | Only an upgrade off `0271` needs someone with Xplor environment access | Revisit if Xplor ever upgrades Core |
| D9 | Import name of Core's Python code | **Decided 2026-12-20 (Tobi):** move `framework`, `app`, `config` and the other top-level packages under `agentflow_core` before the first public release | Nobody outside imports Core yet, so it is cheapest now. Today's general names can clash with a user's own code, and the Python SDK already uses `agentflow` | The ES and Syncly extensions are updated while both names work |

## 7. Open questions

- Is Xplor production also running mirror `main`? (Affects stage 4 risk.) Alec says Xplor's work is done; confirm
  whether Xplor will still upgrade Core at all, or stays frozen on the mirror.
- Which flows did Xplor test by hand on `main`? (Alec; they seed the stage 2 e2e suite.)
- Prod-next GitHub Deployments in `SynclyUS/infrastructure` on 11-28/29 carry feature-branch refs. Plan jobs, or real
  deploys from unmerged branches?
- Does the open-source track publish from a fresh repo (recommended by the audit)? If so, stage 5 moves there.
- Do the S-1 leaked credentials still need rotating? Independent of this plan, but blocks any publish.

---

## Appendix: packaging and the current alpha publisher

This is the reference as it stands on the release line today (including #2667's rules for retiring the shared
branch, which stage 0.3 follows). Stage 1 PRs update it as they land.

### Package consumption

The `agentflow-backend` wheel includes the ASGI application, runtime content, Jinja skill templates, logging and
search configuration, core/catalog/extension migration modules, operational Python scripts, and the Python runner
source and sandbox SDK. `agentflow-serve` starts the installed API with its packaged logging configuration.
`agentflow-migrate-tenants` runs the existing tenant migration orchestrator, including configured extension lineages.
Configure database, Redis, authentication, service credentials, the SugarBun wheel and the Pyodide assets separately, as for the source
image. Database migrations are explicit operations, not an installation side effect.

```bash
# In a consumer environment, after installing an exact wheel version:
export AGENTFLOW_EXTENSION_MODULES=your_extension.module
agentflow-serve --host 0.0.0.0 --port 8000
```

The Package runtime workflow builds candidate distributions and installs the wheel into a clean environment
outside the checkout. It verifies startup/discovery, migration planning, templated skills, logging, sandbox assets
and the server command. It uploads CI artifacts, and does not publish a registry release or deploy a service.
Version 0.2.0 remains the existing project version until the release workflow assigns a new immutable version.
Candidate artifacts are identified by their CI commit and file hash and are not stable-release evidence.

Extensions can consume the package through their own package environment. Source-based consumption remains
supported: the same workflow separately verifies startup/discovery from the checkout, the `main:app` Uvicorn entry
point and the `alembic.ini` migration lineage. Registry access is not required by the source path.

### Tagged alpha packages

The alpha publisher uses GitHub Release assets. Consumers download a wheel and its dependency
snapshot with GitHub authentication, then install the wheel with uv. This is package distribution, with a download
step instead of a Python registry. No core fork or source checkout is needed in a consumer build.

Before activation, a repository administrator must enable **immutable releases** and set the repository variable
`CORE_ALPHA_RELEASES_ENABLED=true`. No token with administration permissions is required by the workflow. While the
repository is private, a consumer needs read access to its contents/releases through a GitHub App token or
fine-grained token. Keep that token in CI secrets or the developer's credential store. Nothing in a running container needs it.

The release source is the current head of `main` in `esconsulting-io/agentflow`, cut by the Release cut workflow
(see [Releases](../AGENTS.md#releases)). The workflow checks the current `main` head when it
builds and again at publication. The prerelease contains the installed-runtime
wheel, `core-requirements.txt` and `core-release.json`, including source
provenance and asset hashes. Published assets and the tag
are locked by GitHub. Existing releases are never overwritten; failed drafts are left for inspection, and retries
use a new tag. Consumers reject mutable releases. Never move or reuse an alpha tag.

Release cut selects the next unused version. Each consumer adopts the published package through its own pin PR
and deployment workflow.

### Retired: the shared alpha branch

Publication moved from `alpha/shared` to `main` on 2026-12-02. The retained bridge revision `0374_shared_alpha`
and the planner in `migrations/reconciled_history.py` keep upgrades from either historical line working.

Pull requests run the same build/install smoke with an **unpublished** sample version. To reproduce a build locally:

```bash
python scripts/build_alpha.py --tag v0.3.0a1 --commit HEAD --output /tmp/core-alpha-candidate
```

The output must be an empty directory. These local files are QA candidates, not a published release.
