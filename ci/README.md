# Local PR checks

Fetch the base and tags first (`git fetch origin main --tags`). Commit all changes, then run
`make preflight` for checks selected by the diff against `origin/main`. Run `make preflight FULL=1`
to run all PR checks, including both test jobs, the mutation matrix, checkout budget, quickstart
and the registered suites. The script accepts `--full` directly. Make consumes long options itself.

Run only trusted code. Checks execute shell commands from the merged revision on your machine.
Use Git with `merge-tree --write-tree`, Bash 5 on PATH (including on macOS), jq, uv 0.13.4 and
Docker with BuildKit, Linux/amd64 support and Compose v2.24.4 or newer. Docker must be able to
mount the system temporary directory. On macOS install Pango with Homebrew for WeasyPrint's
cold import. The runner supplies the Homebrew library directories to that check through uv.
The first run downloads the same dependencies, sandbox
source and model assets as CI. Allow substantial time and disk space for the Docker builds.
There is no upload or receipt submission.

## Manifest

Each `[[checks]]` entry identifies a workflow, job and step. Names are stable log and result keys.
The command is the Actions shell block, including any expressions. For the SugarBun composite
action it is the install and import check. The project's Dockerfile builds the pinned wheel.
`[[setup]]` identifies provisioning, checkout, path selection, reporting, upload and cleanup steps.
Named setup commands are also used locally. Runner disk cleanup and publishing never run locally.

Run `uv run python scripts/check_preflight_manifest.py` to check the manifest against CI.
Lint checks every `run` step in the six workflows listed in the script, including the dispatched
stack suites and only the PR job `checkout-budget` in `load-profiles.yml`. Use the step name
for `ci_step`, falling back to the action path, step ID or unnamed shell command. Keep each
identifier unique within its job. List provisioning steps under `[[setup]]`.

For a check inside a local composite action, `action_step` names the inner step. The SugarBun
image already has its system libraries, so `ci_setup` records the exact CI-only prefix. Lint
compares that prefix plus `command` to the whole inner shell block. Preflight runs only `command`.
Comparison ignores formatting between shell words and treats `$VAR` and `${VAR}` alike.
GitHub expressions are compared literally. The checker never executes the commands.

* `always` includes the migration lock and no-extras checks even for docs. The code and quickstart
  exclusions are shell globs, including slashes. Quickstart still runs for a root README change.
  As in the change detection action, an empty or very large diff runs the code jobs.
* The budget paths, mutation catalog and registered suite change paths select the other checks.
  Full mode runs all six mutation shards and every PR suite. Collection includes the on-demand
  `live-e2e` suite, which needs paid providers and is outside PR execution.
* `[changed]` replaces the full test jobs and their aggregate in default mode. Its result only
  covers `make test-changed`. It cannot attest to full test coverage. For changes to guarded paths,
  the selector includes the catalog tests that check each mutation has exactly one target.
* The runner binds the base and head, paths, job status and matrix values locally. It assumes
  no migration-history exception label. It reserves separate ports for the load harness, health
  check and README example. The quickstart runs in a second disposable copy to isolate its .env.
* `runner = "amd64"` uses Linux x86-64 for Gitleaks and the SugarBun wheel check.
  `runner = "linux"` uses the native Linux architecture with the development dependencies and
  a native build of the pinned wheel. It restores the merged commit inside the container to keep
  host binaries and cached bytecode out of Linux tests. The remaining commands run on the host.
* `make local LOCAL_STORAGE_ONLY=1` uses the local Compose storage without launching a persistent
  API. The test overlay shares one isolated network namespace per run. Tests use two workers to
  limit memory use, a Redis per integration worker, and a disposable pgvector PostgreSQL 16
  volume with smaller buffers than CI. `make test-env` provisions test assets. `make test-ci-local` forwards
  the CI arguments to the shared test script. The integration job uses the existing serial
  partitioner to restart pytest between four batches. All four must supply JUnit and coverage.
  The two memory-pressure cases launch a private Redis 7 process on a temporary Unix socket
  inside the runner. They need no Docker socket or shared Redis configuration changes.
  Stack suites use one stack at a time. The public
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
| `coverage` | Repository-relative `.preflight/lcov.info` with relative SF paths, or null without combined coverage |

Each check has `name`, `command` (manifest text before local bindings), integer `exit_code`,
`duration_seconds` (elapsed time including local setup), and `log_sha256` for the combined output
in `.preflight/<name>.log`. Suite groups also carry `suites`, the exact list of suite IDs requested.
All SHA-256 values are lowercase hex. The full run combines the two shard files using CI's
coverage command and enforces its 16 MiB and relative path checks.
