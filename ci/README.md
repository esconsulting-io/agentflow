# Local PR checks

Fetch the base and tags first (`git fetch origin main --tags`). Commit all changes, then run
`make preflight` for checks selected by the diff against `origin/main`. Run `make preflight FULL=1`
to run all PR checks, including both test jobs, the mutation matrix, checkout budget, quickstart
and the registered suites. The script accepts `--full` directly. Make consumes long options itself.

Run `make preflight-local` to run every PR check regardless of changed paths, except `integration` and the
two checks that need its results, `diff-coverage` and `shards`. Hosted CI runs those three. The command
waits for exclusive use of the local preflight budget, like fast mode. At most four pytest workers run at
once across all groups, and the database group starts first. Its result has `full: false`.

No receipt may cover `test`, `test / unit` or any `test / integration shard`. The required `test` check fails when
any of those jobs fails or an integration shard is missing, and it combines their coverage. Lint rejects the names in
`eligibleChecks` and in any `preflight-receipt` lookup.

Run `make preflight-fast` for a Bugspray receipt. The `[fast]` tables map each eligible workflow
and job ID to the exact check name requested by its receipt action. This mode runs every manifest
step for those jobs regardless of changed paths. In `.preflight/result.json`, each job reports
the first nonzero exit code (or zero), summed step seconds, newline-joined commands and the SHA-256
of concatenated step logs in manifest order. Individual step logs remain in `.preflight/`.
Fast mode waits for exclusive use of the local preflight budget so cold imports can use spare CPUs.

Run only trusted code. Checks execute shell commands from the merged revision on your machine.
Use Git with `merge-tree --write-tree`, Bash 5 on PATH (including on macOS), jq, uv 0.13.4 and
Docker with BuildKit, Linux/amd64 support and Compose v2.24.4 or newer. Docker must be able to
mount the system temporary directory. On macOS install Pango with Homebrew for WeasyPrint's
cold import. The runner supplies the Homebrew library directories to that check through uv.
The first run downloads the same dependencies, sandbox
source and model assets as CI. Allow substantial time and disk space for the Docker builds.
There is no upload or receipt submission.

## Local concurrency

Use `PREFLIGHT_SERIAL=1 make preflight` to run one group at a time. Set
`PREFLIGHT_CPUS` and `PREFLIGHT_MEMORY_GIB` to positive whole numbers to lower
the admission budget. Serial and parallel runs use the same worker limits.
The smaller of host and Docker capacity (including Linux affinity and cgroup v2
quotas) leaves one CPU and at least one eighth of RAM in reserve, down to a
minimum budget of one CPU and one GiB. With at least eight remaining CPUs and
48 GiB, two worktrees can each claim half. Otherwise worktrees queue. Locks
are local to the user under `~/.cache/agentflow/preflight`.

Each group uses a separate merged clone, scratch directory and Compose project.
Linux runners share the immutable checks image built by the first project
to request it. Preflight removes its tag after all projects exit.
Checks sharing a writable environment run in order. Linux checks outside the registered suites share one
runner and database. A failed migration blocks drift comparison. Failed test
jobs or missing reports block coverage and its consumers. The result always
lists checks in manifest order. A second invocation in the same checkout exits
without disturbing the first.

`Allocation` in `scripts/preflight_capacity.py` supplies the CPU and GiB
reservations and pytest worker count. Child commands receive the two budget
variables above for their group. Cold imports use at most one worker per
allocated CPU and per two GiB. These are scheduling estimates for process
trees, including cold imports, compilers and services. Docker enforces limits
on the Linux runner and amd64 probes. Host tools and BuildKit can exceed their
estimates. Profile spans record each group's reservation on each check.

### Local pytest settings

The Linux group requests four CPUs and 24 GiB. The manifest defaults to four workers and one
batch per tier. Below 24 GiB integration uses four sequential duration-balanced batches to
release memory between runs. Below 20 GiB the runner reserves four GiB plus eight per worker,
otherwise eight plus four per worker. One process is the minimum. Three GiB of the allocation
are kept outside the runner for services. The result records the effective workers and partitions.

Use `PREFLIGHT_INTEGRATION_WORKERS=1 make preflight FULL=1` for a serial database run
without an xdist controller. `PREFLIGHT_UNIT_WORKERS`, `PREFLIGHT_CHANGED_WORKERS`
and `PREFLIGHT_MUTATIONS_WORKERS` independently lower the other limits. Set `PREFLIGHT_INTEGRATION_PARTITIONS` or
`PREFLIGHT_UNIT_PARTITIONS` to a positive integer to reproduce a particular split.
Changed mode runs its selected files once, in one pytest session for unit tests and one for database tests. A worker crash fails the check without restarting.
These settings are local only.

## Optional timing benchmark

With the prerequisites above, a complete Git history and Docker Buildx with the
`docker-container` driver's `default-load` support, run this from the repository root
on Linux or Apple Silicon. Review the pinned revisions first. They run trusted code
and need the same network access as normal preflight.

```sh
uv run --locked python scripts/benchmark_preflight.py
```

Allow hours. Each mode gets a new temporary uv cache and a disposable BuildKit
builder. The benchmark never prunes shared caches. Docker daemon images (including
Compose service images), OS page cache, installed toolchains and upstream registry
caches can be warm throughout. “Fresh” refers to the two isolated caches only.
Changed runs first, then full. Each mode runs these cases in order against each
commit's first parent, then repeats the last case. All twelve invocations do
a new checkout and run all selected commands. There is no pass reuse, receipt
lookup, submission or change to the version 1 result. The benchmark uses this
checkout's Makefile and instrumentation with the historical tree's manifest and
check implementations. See `CASES` in [the driver](../scripts/benchmark_preflight.py)
for full Git IDs.

| Case | Input | Cache state |
| --- | --- | --- |
| python | #3582 rehearsal script | fresh |
| docs | only the configuration reference change from #3313 | warm, new tree |
| guarded | all of #3313 including config/settings.py | warm, new tree |
| suite | #3590, including registered suite paths | warm, new tree |
| migration | #3545, migration 0511 | warm, new tree and same-tree repeat |

For a shorter experiment, append e.g. `--cases python migration --modes full`.
Compare like trees between modes. The first case and last repeat differ in workload
by default, so their difference alone does not measure cache savings. To measure
a particular change fresh and repeated, select it alone with `--cases`.

The parent measures wall seconds around each make process with a monotonic clock,
including uv startup, the merged checkout, log and result writes and cleanup.
Preparing the historical input and disposing of the benchmark caches are outside
that interval. Results are under `.scratch/preflight-<UTC>/`. Reprint a saved
table with `uv run python scripts/benchmark_preflight.py --summary DIRECTORY`.
A failed command still contributes diagnostics and makes the benchmark exit nonzero.
Do not interpret partial runs as passing schedules.

* `host.json` records hardware and Docker capacity. Each run JSON includes its
  UTC start, monotonic start/end, cache state, identities, exit status and spans.
  Check spans include nested operations. Their `execution` subtracts only the
  same check's setup, reporting and teardown. The Linux environment build appears
  once as setup. Commands that internally build and test (such as first chat)
  remain intact. Worker counts describe configured concurrency, not utilization.
  `host_cpu_seconds` on a check span is the user and system time of its host commands. It leaves out
  containers and image builds, which are not their child processes.
* `pytest` sums worker seconds for setup, call and teardown across the main Linux
  pytest jobs. It lists the 15 most expensive modules and fixture setups by
  cumulative duration. Fixture times are included in setup. Neither these totals
  nor overlapping spans can be added to estimate parent wall time.
* `host_samples` contains approximately one-second samples of host used RAM
  (total minus available, bytes), cumulative user plus system CPU seconds and
  cumulative disk bytes read/written. Difference the counters for a window.
  `peak_used` is the largest sample. Docker kill and OOM events are daemon-wide.
  A normal shutdown can generate a kill event. Use an idle machine when possible.
  Other activity affects these readings. Diagnostics omit logs, command lines,
  test parameters and environment values.

## Manifest

Each `[[checks]]` entry identifies a workflow, job and step. Names are stable log and result keys.
The command is the Actions shell block, including any expressions. For the SugarBun composite
action it is the install and import check. The project's Dockerfile builds the pinned wheel.
`[[setup]]` identifies provisioning, checkout, path selection, reporting, upload and cleanup steps.
Named setup commands are also used locally. Runner disk cleanup and publishing never run locally.

Run `uv run python scripts/check_preflight_manifest.py` to check the manifest against CI.
Lint checks every `run` step in the seven workflows listed in the script, including the dispatched
stack suites and only the PR job `checkout-budget` in `load-profiles.yml`. Use the step name
for `ci_step`, falling back to the action path, step ID or unnamed shell command. Keep each
identifier unique within its job. List provisioning steps under `[[setup]]`.

For a check inside a local composite action, `action_step` names the inner step. The SugarBun
image already has its system libraries, so `ci_setup` records the exact CI-only prefix. Lint
compares that prefix plus `command` to the whole inner shell block. Preflight runs only `command`.
Comparison ignores formatting between shell words and treats `$VAR` and `${VAR}` alike.
GitHub expressions are compared literally. The checker never executes the commands.

* `always` includes the migration lock check even for docs. The code and quickstart
  exclusions are shell globs, including slashes. Quickstart still runs for a root README change.
  As in the change detection action, an empty or very large diff runs the code jobs. Lint requires
  `[scope.code]` and `[scope.quickstart]` to equal the `non-code` globs in `ci.yml` and
  `quickstart-e2e.yml`.

## Paths outside Core CI

`web/` holds the standalone web app. It is not part of the Core package. A change only under
`web/` (or other non-code paths) skips the Core jobs. Required checks still report:

* `ci.yml` and `quickstart-e2e.yml` list `web/*` in their `code-changed` gate, which compares the commit with its
  first parent. Lint, typecheck, the test jobs and the quickstart run it themselves and skip their steps, because
  waiting for another job would delay the required checks. The other jobs wait for `changes` and are skipped by `if`.
  Either way the required checks report success. `test` fails if some test jobs ran tests and others found no change
  (`scripts/ci_test_decision.py`). Bash `[[ == ]]` lets `*` match `/`, so `web/*`
  matches `web/src/App.vue`. Preflight's `fnmatchcase` treats the same globs the same way. A diff of
  300 files or more still runs everything.
* `stack-e2e.yml`, `mutation-gate.yml`, `api-contract-impact.yml` and `package-runtime.yml` are
  not required checks. They use `paths-ignore: web/**` to skip the whole workflow. Use the gate
  pattern instead if any of them becomes required. Otherwise its check stays pending.
* Client package releases ignore `web/`. The `package*.json` filter in `client-packages.yml` uses
  GitHub's `*`, which does not match `/`, so it matches only root files. `scripts/sdk/prepare-release.mjs`
  passes plain git pathspecs (`package-lock.json`, `packages/sdk-ts`, `cli`, ...), which are anchored at the
  repository root. `web/package.json` and `web/pnpm-lock.yaml` change neither.
* `web-ci.yml` is the reverse: it runs on every PR, and its `web changes` job skips the web suites unless the PR
  changes `web/`, a `web-*` workflow or the actions they use. See [`web/docs/ci/ci.md`](../web/docs/ci/ci.md). A change
  to a `web-*` workflow still counts as code for Core CI, whose secret scan covers `.github/`.
* The budget paths, mutation catalog and registered suite change paths select the other checks.
  Full mode runs all six mutation shards and every PR suite. Collection includes the on-demand
  `live-e2e` suite, which needs paid providers and is outside PR execution.
* `[changed]` replaces the full test jobs and their aggregate in default mode. Its result only
  covers the tests `make test-changed` selects. It cannot attest to full test coverage. For changes to guarded paths,
  the selector includes the catalog tests that check each mutation has exactly one target.
* The runner binds the base and head, paths, job status and matrix values locally. It assumes
  no migration-history exception label. It reserves separate ports for the load harness, health
  check and README example. The quickstart runs in a second disposable copy to isolate its .env.
* `runner = "package"` builds Core distributions in a separate clone and verifies the installed
  wheel from outside the checkout and the source runtime inside it. A receipt skips the PR
  artifact upload along with the build. Pushes to main still build and upload the distributions.
* `runner = "amd64"` uses Linux x86-64 for Gitleaks and the SugarBun wheel check.
  `runner = "linux"` uses the native Linux architecture with the development dependencies and
  a native build of the pinned wheel. It restores the merged commit inside the container to keep
  host binaries and cached bytecode out of Linux tests. The remaining commands run on the host.
* `make local LOCAL_STORAGE_ONLY=1` uses the local Compose storage without launching a persistent
  API. The test overlay shares one isolated network namespace per run. Tests use up to four workers to
  limit memory use, a Redis per integration worker, and a disposable pgvector PostgreSQL 16
  volume with smaller buffers than CI. `make test-env` provisions test assets. `make test-ci-local` forwards
  the CI arguments to the shared test script. Every partition must supply a unique selection, JUnit and coverage.
  The two memory-pressure cases launch a private Redis 7 process on a temporary Unix socket
  inside the runner. They need no Docker socket or shared Redis configuration changes.
  With at least four CPUs and 20 GiB available to preflight and multiple suites
  in a group, two lanes each reserve two CPUs and 10 GiB through the scheduler.
  The two lanes alternate selected stack IDs. When at least three ordinary
  suites are selected and another CPU and seven GiB fit, a third lane can run
  ordinary suites alongside the other Linux checks. Estimated durations balance
  ordinary suites across lanes, preserving registry order within each subset.
  Each runs the manifest commands with its own
  checkout, network namespace, fixture environment, storage, Postgres and Redis.
  Each lane with stack IDs boots one stack, runs its stack suites in sequence, then tears it down
  before provisioning the ordinary tenant. Smaller budgets, single-suite groups
  and `PREFLIGHT_SERIAL=1` retain the shared Linux runner and one stack. The public
  site address for the fake internet is bound only on that project's loopback interface.

## Result format, version 1

A run pins both commits, computes the merge tree, and checks it out in a temporary clone with
the base as first parent. A conflict or dirty checkout invalidates the previous result.
Check the process exit status and `passed` before using `.preflight/result.json`. A failed
check still gets a log and result. A setup failure counts against the affected check.

| JSON field | Meaning |
| --- | --- |
| `version`, `full`, `passed` | Integer format version and boolean run mode and outcome |
| `head_commit`, `head_tree` | Original Git object IDs before merging |
| `base_branch`, `base_commit`, `merged_tree` | Remote-tracking ref, pinned base ID and tested Git tree ID |
| `manifest`, `manifest_sha256`, `uv_lock_sha256` | Manifest path and SHA-256 hashes of the merged files' bytes |
| `versions` | Python, uv, postgres and redis version strings keyed by lowercase name. Unused services are null |
| `checks` | Ordered list of executed checks. Missing names have no evidence |
| `coverage` | Repository-relative `.preflight/lcov.info` with relative SF paths, or null without combined coverage or when the change touches no measured file |

Outside fast mode, each check has `name`, `command` (manifest text before local bindings), integer `exit_code`,
`duration_seconds` (elapsed time including local setup), and `log_sha256` for the combined output
in `.preflight/<name>.log`. Suite groups also carry `suites`, the exact list of suite IDs requested.
All SHA-256 values are lowercase hex. The full run combines the two shard files using CI's
coverage command and enforces its 16 MiB and relative path checks.

Registered checks keep their original `suites` order. Each entry of
`suite_results` records the exit code, wall time in `duration_seconds` and
pytest `seconds` summed by setup, call and teardown. Wall time also includes
collection and interpreter startup. Shared provisioning and shutdown belong
to the lane and are recorded separately in profiling spans and group logs.
See `.preflight/suites/<id>/` for the log, JUnit and timing files. Missing
evidence fails the group. Logs can contain fixture data and stay local.
