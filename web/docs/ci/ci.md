# CI

One workflow, `Web CI` (`.github/workflows/web-ci.yml`), runs on every PR and before
every deployment. Its `web changes` job skips the suites when a PR changes nothing
under `web/`, in a `web-*` workflow, or in the `install-web-dependencies`, `browser-image` or
`code-changed` actions. A skipped job counts as passing for branch protection, and a
failed `web changes` job runs everything. Three suites report separately, so a
failure names its suite at a glance. All three can be required checks:

| Check | Runner | Runs |
|---|---|---|
| `web static checks` | `ubicloud-standard-8` | Comment ratchet, lint rule contracts, ESLint, Stylelint, Vue types, the web-dev Worker build plus a Wrangler deploy dry run, scene and viewport coverage, a secret scan of the change (gitleaks, `.gitleaks.toml`) and `pnpm audit --prod --audit-level=high`. They run in parallel through `scripts/ci/checks.mjs`, so one failure never hides another; the job summary lists every check with its time. |
| `web unit tests` | `ubicloud-standard-4` | `pnpm test`, the full unit suite. |
| `web browser tests` | 6 × `ubicloud-standard-16`, then `ubicloud-standard-2` | The full functional Playwright suite, split over six `web browser shard` jobs in the pinned Playwright image (below). Runs before every deployment; on PRs only while main is red (below). `@responsive-only` cases run nightly. |

## Northwind on pull requests

The same change detection job independently selects [Northwind](../../tests/stack-smoke/README.md)
for changes under `web/`, Core scope and sign-in paths, or the smoke harness and example.
It runs alongside the other suites regardless of main’s browser status. It calls the existing stack workflow
with the PR merge commit and the `northwind` profile. A selected failure fails Web CI.
The release cut still runs both smoke cases and reports failures without blocking the release.

## Browser tests run after merge

The browser suite runs on every main push that changes the web app, before deployment. On a PR, the
`main browser status` job reads the newest finished main run of `web-deploy-dev.yml`:

- Main's browser suite passed: the PR skips `web browser tests`.
- Main's browser suite failed: every web PR runs the full browser suite against its
  merge with main. Unrelated PRs fail, because main's breakage is in their merge
  result, so no other web PR merges until main is fixed. The PR that fixes main
  passes and can merge.
- No finished main result, or the lookup fails: the PR runs the suite.

A browser regression can therefore reach main. It cannot deploy, and it blocks
the next web PRs until it is fixed.

Static checks and unit tests run in full on every web PR. There is no affected-test selection and no wall-clock budget.
Test retries stay disabled (`scripts/browser-timing-reporter.mjs` fails a run that retried, skipped or lost a collected
case). A flaky failure is fixed in the test, but a job may be re-run.

### Browser shards

Each `web browser shard` job collects the whole suite and runs every sixth test (`scripts/ci/browser-shard.mjs`), which
keeps the shards even without recorded durations. The `web browser tests` job (`scripts/ci/browser-gate.mjs`) is the
required check. It fails when a shard failed, was cancelled, reported nothing or ran no tests, and when the tests that ran
are not exactly the collected ones, each once. `main browser status` reads only this job.

Start with the `web browser tests` job when a test fails: it lists every failed test with its error and links to the shard,
whose log has the page state. "Re-run failed jobs" repeats only the failed shards and this job.

The shards run in the pinned Playwright image without Firefox, WebKit and the headed Chromium. `.github/actions/browser-image`
makes that copy once and keeps it in the Actions cache, because downloading the full 1 GB image took up to a minute in every
shard. Only files are removed, so the browser, libraries and fonts are those of the pinned image.

Each shard builds the test app itself. A separate build job would delay every shard by its own setup, which takes longer
than the build.

Every job runs on x64 Ubicloud runners. Do not add `ubuntu-latest` or ARM
runners: ARM produced most of the timing failures under an earlier sharded setup.

## Deployment

`.github/workflows/web-deploy-dev.yml` calls the same `Web CI` workflow for each main
push that changes the web app and builds the web-dev Worker in parallel. `scripts/ci/release-candidate.mjs` lets the deploy job
publish only the exact pushed main revision, and only after CI and the Worker
build succeeded in the same run. A revision skips deployment when a newer run of this workflow exists on main
(`scripts/ci/superseded-deploy.mjs`). A later Core-only commit starts no run, so it
does not supersede a web deployment.
The existing account, hostname, API and hosted-configuration checks remain.

`.github/workflows/web-deploy-chat.yml` deploys the web-chat Worker. It runs only by manual dispatch on main, calls the
same `Web CI` workflow first, and reads the `web-chat` GitHub environment. [The README](../../README.md#web-chat) lists its
variables and how the site stays closed.

## Container image

`web-image.yml` builds `web/Dockerfile` on every PR that changes `web/`, checks that the package token is not in the
image, and starts the container. It is separate from `Web CI`, so it never delays or blocks the web-dev deployment.
The image is not published. See [the container guide](../container.md).

## Nightly

`web-responsive-nightly.yml` runs the `@responsive-only` and `@viewport-matrix`
cases on their small-screen dimensions in one `ubicloud-standard-16` job.
