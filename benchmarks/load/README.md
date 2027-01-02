# Load profiles

Three profiles measure a running AgentFlow and write one result file per run:

- `read_path`: every GET route the API exposes. The targets come from the server's own `/openapi.json`, so a new
  route is measured without anyone adding it to a list.
- `write_path`: create/read/update/delete cycles for the object types in `cycles.json`. Writes need valid bodies and
  some are destructive, so they are listed explicitly; the run reports how many of the API's write operations the
  cycles reach.
- `chat`: streamed chat turns, each a new conversation. By default the model is the stand-in provider in
  `stub_provider.py`, whose reply is fixed and free, so the numbers describe AgentFlow's own work around the
  provider call.

There are two documented ways to run them:

| | Command | Where the data lives | Removed afterwards |
| --- | --- | --- | --- |
| Local and CI | `benchmarks/load/run_local.sh --enforce-budget` | A disposable PostgreSQL and Redis in Docker | Containers, volumes, processes |
| Deployed | `uv run python benchmarks/load/tenant.py run --base-url ... --environment ...` | A throwaway tenant on the target | The tenant's database and bucket |

Both write results under `tests/results/load` (gitignored) and exit non-zero when the run is not acceptable.

## Single-tenant and concurrent multi-tenant campaigns

`campaign.py` runs a bounded read/chat comparison on **prepared test tenants**. It does not provision tenants,
change provider routing, change admission limits, or delete a tenant/database/bucket. Select an environment set
aside for load before increasing traffic: tenant data isolation does not isolate shared service capacity.

Machine workloads need only one service identity per tenant; virtual users supply concurrency. Use a normal
tenant-bound machine token with conversation/chat permissions and return its canonical service owner ID from
the credential command below. Obtain each environment's tokens through its supported issuer or exchange.
Conversation and chat calls require `agentflow:conversations` and `agentflow:agent:chat`; cancelling unfinished
chat during cleanup also requires `agentflow:cancellations`. Without that grant, retry cleanup after owned runs
finish. The durable fixture ledger retains any incomplete cleanup; the runner does not change client grants.
The read workload uses conversation APIs; it does not require browser login or human-only agent discovery.
Supply the intended agent ID explicitly. Conversation creation checks that agent and the authenticated owner.

Copy `campaign.example.json` outside the repository and replace its target, deployed revision/image, agent IDs,
model, and credential commands. The example latency limits are exercise settings, not product SLOs. Set your
own limits or omit them to collect measurements with an **Inconclusive** performance verdict.

Each actor's command is executed as an argument array, without a shell. It receives `LOAD_TENANT` and
`LOAD_ACTOR` and must print only this JSON object:

```json
{
  "token": "<bearer token from the supported authentication flow>",
  "tenant": "load_a",
  "user_id": "<canonical authenticated conversation owner ID>",
  "scope_key": "tenant:load_a",
  "expires_at": 1793296800
}
```

The command owns obtaining valid credentials and reporting their authenticated identity, tenant, scope and
Unix expiry. For a direct tenant identity, use a stable tenant scope key. For mapped runtime sessions, derive
it from the authenticated product/HQ/account scope path; do not use token generation or expiry as the key.
The runner checks authenticated API access and the owner returned by conversation creation. It refuses
duplicate identities within a tenant, changed owner/scope bindings, and credentials that cannot last through a stage
plus its completion/drain window. It refreshes between stages; it does not renew tokens during a stage.
The required lifetime is the stage duration plus `drain_seconds` plus a 150-second request/completion window.
With Fabrikam's five-minute M2M sessions, use 30- or 60-second stages rather than the 300-second default.
An unsupported duration fails before fixture creation. Long fixture preparation renews sessions independently;
the runner obtains fresh stage credentials after preparation without changing the authenticated owner or scope.
No `x-agentflow-user-id` impersonation header is sent. A local development bypass is not hosted authentication proof.

Keep bearer tokens out of manifest arguments and files committed to Git. The manifest contains credential
command references, never literal bearer tokens. Temporary k6 plans are private and outside result artifacts;
normal cleanup and recovery remove the recorded plan directory. Commands and raw credential errors are not
copied into reports. The supplied revision/image are recorded as operator assertions, not verified deployments.

```bash
# Mocked chat: only on a service already configured for the stand-in.
uv run python benchmarks/load/campaign.py run /path/to/campaign.json

# Real chat: explicitly consumes provider budget, including preflight/warmup.
uv run python benchmarks/load/campaign.py run /path/to/campaign.json --allow-real-inference
```

Use the model that the target tenant actually permits. Fabrikam's normal Bedrock composition needs its allowed
Bedrock model and real inference; the Anthropic stand-in is not a per-tenant switch for that composition.
`max_chat_turns` caps the entire planned matrix, including one warmup per actor and the extra arrival slot in
each chat stage. The budget is checked before any target request. It is a turn ceiling, not a dollar ceiling.

The first tenant supplies the single-tenant baseline. With two or more tenants, the same command also runs:

| Comparison | Global offered rate |
| --- | --- |
| `single` | Each configured rate on the first tenant |
| `multi_same_total` | The same total rate, distributed evenly across all tenants |
| `multi_same_per_tenant` | The configured rate multiplied by the number of tenants |

One k6 arrival stream rotates through tenants, then their real actors. Virtual-user slots are execution
capacity, not authenticated identities; reports count actors actually observed under load. Read and chat profiles
run separately. Each rate gets its own measurement window and original k6 summary. The command stops further
load after a failed stage or interruption and keeps the completed and partial evidence.

Reads cover conversation lists and an owned conversation's metadata/timeline, with response identity
checks. Fixtures are created through the API. When chat is selected, one preflight turn per actor seeds short
history and verifies provider routing. Every measured chat gets a fresh, precreated conversation, so fixture
creation is outside its latency measurement. Those stage conversations are drained/removed before the next
stage; final cleanup removes the initial fixtures. Reads alone seed empty conversation shells and call no model.
Cleanup checks the durable runs of each owned conversation, cancels only its active runs, and verifies removal.
An incomplete cleanup fails the campaign and names remaining objects in `resources.jsonl` and the receipts.

The result directory contains:

- `report.md`: global and per-tenant outcomes, latency percentiles, observed identities, slowest tenant, and limits.
- `campaign.json`: configuration without credentials, exact stage windows, dataset sizes, configured versus
  observed actors, offered/achieved work, optional ECS/Aurora observations, generator CPU/RSS and cleanup receipts.
- `stage-*.summary.json` and `stage-*.k6.log`: original k6 evidence for each measured level.
- `resources.jsonl`: fsynced object ownership ledger for interrupted-run recovery.

A failing tenant cannot pass through a healthy global average. Each tenant and the overall stage must meet
the 99% success floor and 1% rejection limit; global dropped iterations are limited to 1%. Configured p95
limits apply to both overall and tenant distributions. Missing required timing or unmeasured tenants are
Inconclusive. Percentiles come directly from their respective distributions and are never averaged. Sparse
tails, server-event first text, missing AWS telemetry and unmeasured provider cost remain explicit limitations.
No browser latency, tool-journey coverage, security isolation, or autoscaling certification is implied.

After an interrupted or killed run, repeat cleanup using the same target/actor manifest and result directory:

```bash
uv run python benchmarks/load/campaign.py cleanup /path/to/campaign.json tests/results/load/campaigns/<run-id>
```

Cleanup obtains fresh credentials, stops only the recorded k6 process after checking its creation time and
command, recovers ambiguous conversation creates using their run-owned origin IDs, and preserves unrelated
tenant data. A lock prevents concurrent run/cleanup operations. Exit 1 means failure/interruption or leftover
objects; exit 0 means measurements completed without those failures. Read the reported verdict: without
latency limits a complete run can still be Inconclusive.

The existing load self-check command includes campaign checks using real k6 against a controlled local API,
without any customer credentials, tenants or provider calls:

```bash
uv run python benchmarks/load/campaign_self_check.py
```

### Diagnosing overload

Campaign chat timing separates accepted-to-run preparation from run-start-to-first-text. The latter includes
agent and provider work; neither metric isolates CPU time. Existing server `chat_preparation.duration_ms`
metrics break preparation down by `step` and `surface`.

Failures are counted by a fixed classification allowlist. Each k6 VU retains at most three safe samples in the
stage's `.k6.log`, containing the client-generated `X-Request-ID`, actor alias, status and classification.
Response bodies, arbitrary error text, bearer tokens and server-supplied IDs are never copied to these samples.
Use the request ID to find server traces/logs. Unknown errors remain `http_error`; classification alone is not a
root-cause diagnosis. Server streaming refusals may come from local, global, tenant or user capacity.

Set `max_vus` for the concurrent requests that the offered rate and slow turns require. For example, 2 turns/s
with 30-second turns needs about 60 active requests before adding headroom. Raising this cap does not raise the
offered arrival rate or the preallocated turn budget. One machine actor per tenant can still encounter a
fleet-wide per-user stream limit; adding tasks does not raise that limit.

The report records the configured VU cap and dropped arrivals separately from HTTP refusals. Any dropped
arrivals mean the generator did not sustain the full offered workload; the stage cannot establish a server
capacity ceiling. Hold scaling experiments through policy evaluation, cooldowns, task startup and recovery.

## What a run records

Per operation:

- `checkouts_per_request`: pool checkouts the application reports while requests are sent serially. One request
  that shares a single session scope takes one checkout.
- `queries_per_request`: queries counted by `pg_stat_statements` over the same requests.
- `connection_hold_ms_per_request`: total time connections were checked out.
- `serial_p50_ms`: median latency of the serial requests (`read_path` only; counting slows individual writes).
- `p50_ms`, `p95_ms`, `error_rate`, `check_rate`: from the k6 phase.

Per run, so a result can be traced back to what produced it: `run_id`, commit, branch, environment,
authentication mode, inference mode and the stand-in's timing, the workload (rates, durations or stages, serial
sample sizes), the seeded dataset, requested against achieved iterations per second, dropped iterations, and the
acceptance verdict with every violation. Results are named `<commit>-<run id>.json`, so repeating a run adds a
file instead of replacing one.

Checkouts and queries do not vary between runs on the same dataset, so treat any change as real. Latency varies
with the machine; compare runs taken on the same host.

## What fails a run

The result file is written first, then the run exits 1 for any of these:

- k6 exited non-zero or wrote no summary.
- A limit in `acceptance.json` is broken: request error rate, check pass rate, dropped iteration rate, and for
  chat the completed and rejected turn rates.
- A measurement a limit needs is missing, an operation was never called under load, or the workload is empty.
- A route failed that is not declared in `known_failing` with that status.
- With `--enforce-budget`: an operation is over its checkout budget, a route has no fixture and no budget entry, or
  the server sent no pool metrics.

Latency is reported and not gated, until there is a stable baseline to gate against. To change a limit for one
run pass `--acceptance <file>`; a fork keeps its own `acceptance.json` in its overlay directory.

Checks are exact rather than "any 2xx":

- A chat turn completed only if the root call's `end` event reports success and its result is the stand-in's
  reply. A cancelled turn also emits `end`; it is counted as cancelled.
- Each cycle step lists the response fields it `expect`s, so a read must return the object the cycle created and
  an update must return the change it made. (`agent_display_name.read` only checks the agent's identity: every
  iteration changes that one shared setting.)

Coverage keeps three things apart: routes excluded on purpose by a rule in `routes.json`, routes with no seeded
fixture (`uncovered`), and routes that returned an error (`failing`). A failing route is left out of the load
phase but stays in the result, the job summary and the acceptance check.

The local profile uses an unscoped development-bypass actor. It deliberately excludes
`GET /api/v1/llm/model-access` and `GET /api/v1/llm/config/pdf-vision`, which require a non-delegated human with an explicit chat or admin grant;
that actor must receive 403. `test_model_access_viewer.py` preserves this negative boundary, and
`test_model_access_viewer_postgres.py` covers successful scoped-human reads, tenant isolation and the
four-column query. `test_llm_config_endpoint.py` covers scoped PDF preview and saving.
A successful local read-path profile does not measure these excluded endpoints.

The development actor also lacks the bearer required by `GET /api/v1/tenants` and `GET /api/v1/scopes`.
The profile excludes those two operations. `test_runtime_auth.py` checks the 401 response, tenant isolation
and provider call counts for one and 501 scopes.

The development actor has no verified directory scope, so the read profile excludes
`GET /api/v1/admin/usage/cache-reports`. The unscoped request must return 403.
`tests/integration/api/test_usage_summary.py` checks that refusal before any usage SQL
and measures authorized reports against PostgreSQL.

## Inference

No profile calls a model unless it says so:

| `--inference` | Profiles | What it means |
| --- | --- | --- |
| `none` | `read_path`, `write_path` (default) | No model is called. |
| `mocked` | `chat` (default) | The server must be routed to `stub_provider.py`. The first turn has to come back with the stand-in's exact reply or the run stops before applying any load. |
| `real` | `chat` | Spends provider budget. Refused without `--allow-real-inference`. |

`--latency-only` is unrelated to inference: it only skips the database counts for a server whose database the
runner cannot reach.

AgentFlow has no per-tenant provider base URL, so the stand-in cannot be scoped to one tenant. It is configured
for the whole server process with `ANTHROPIC_API_BASE` (`run_local.sh` does this), which makes mocked chat on a
deployed environment a property of that environment: use a designated load-test environment whose service is
started with `ANTHROPIC_API_BASE` pointing at a stand-in it can reach
(`stub_provider.py --host 0.0.0.0 --port 18200`). Pointed at any other environment, a mocked run sends one turn,
sees an answer that is not the stand-in's, and stops.

Routes that call provider inventory APIs with the configured keys are skipped unless `--include-provider-bound` is
passed.

## Local and CI: one command

```bash
benchmarks/load/run_local.sh --enforce-budget
```

starts a disposable PostgreSQL and Redis in Docker, the stand-in provider and AgentFlow, seeds the tenant, runs all
three profiles, and removes what it started. It initializes reporting coverage and runs the reporting-only worker
so usage reads remain available across UTC hour boundaries. It needs Docker, uv and k6. Extra arguments go to
every `run.py run` call, and `PROFILES="read_path"` limits which profiles run.

Isolation does not rest on `DATABASE_URL`: tenant connections, migrations and provisioning each prefer `AURORA_*`
or `POSTGRES_*` when those are set, and a shell or `.env` may carry them. The wrapper pins all of them, blanks
cloud credentials and every provider key but the stand-in's, and then runs `destination.py`, which resolves the
database the same ways the application does and refuses to continue unless each one reaches the container this
run started.

On exit, including after a failure or Ctrl-C, the containers and their volumes, the stand-in, reporting worker and
server are removed. Result files, the dataset manifest and the run's logs (`tests/results/load/logs/<run id>/`) are kept.

`LOAD_SELF_CHECK=1` also runs `self_check.py`, which proves the harness fails when it should: cancelled and
wrongly answered chat turns, k6 failures, broken limits, a database destination that is not the disposable one,
and a throwaway-tenant run that is interrupted or killed mid-load. Each local HTTP stand-in must stop and
join its server thread before the next check, including when a check raises.

If a profile fails, look for `Load phase <name> exited with status <code>` in the job log. The runner keeps
collecting ordinary violations. A signal exit stops the run immediately and preserves the exit status through
cleanup. Python's fault handler prints thread stacks to stderr on fatal faults when possible.

## Deployed: a throwaway tenant

```bash
AUTH_TOKEN_COMMAND='<command that prints a bearer token for $LOAD_TENANT>' \
  uv run python benchmarks/load/tenant.py run --base-url https://<host> --environment loadtest
```

Each run owns one tenant, `loadtest_<run id>`, and nothing else on the environment:

1. The tenant and run are recorded in `tests/results/load/tenants/<tenant>.json` before anything is created.
2. The load operator needs the `agentflow:tenants:provision` and `agentflow:tenants:deprovision` machine scopes for the disposable tenant. It is provisioned with `POST /internal/tenants/{tenant}/provision` and seeded through the API:
   200 conversations (`--conversations`), one object for each cycle flagged `seed`, and an enrolled budget
   authority. Conversations have no message history on a deployed run: history is seeded by running real chat
   turns, which would call the environment's real model. The manifest in each result says so.
3. `read_path`, `write_path` and `chat` run with `--latency-only`. Arguments after `--` go to every `run.py run`
   call.
4. Load is stopped, outstanding turns are cancelled, and `--drain-seconds` pass for end-of-turn writes.
5. The tenant is removed with `DELETE /internal/tenants/{tenant}`, which drops its database and bucket, and the run
   fails unless the server then reports the tenant database gone.

Write cycles still delete what they create, as a client would. Teardown is the guarantee behind them: it covers
seeded data, chat conversations, changed settings and whatever an interrupted cycle left behind.

Teardown also runs when a profile fails and when the run is interrupted. If the process is killed outright, the
ledger still names the tenant and the load process:

```bash
uv run python benchmarks/load/tenant.py list
uv run python benchmarks/load/tenant.py teardown --all
```

`teardown` can be repeated; it succeeds once the tenant is verifiably gone.

The token must belong to a tenant administrator of the throwaway tenant and be accepted on user routes; a token
carries its tenant, which is why one is minted per run. A bearer token is a single user, so chat concurrency on a
deployed run is bounded by the per-user stream cap. If the environment does not serve `/openapi.json`, export the
document from the same commit (`scripts/export_openapi.py`) and pass `-- --openapi <file>`.

`--dev-bypass --teardown database` runs the same lifecycle against a local development server, where there is no
object storage for the deprovisioning endpoint to delete.

### Scaling scenario

`--stages` replaces the fixed rate with ramp, hold and ramp-down. Each stage moves to its rate over its duration:

```bash
uv run python benchmarks/load/tenant.py run --base-url https://<host> --environment loadtest --profiles chat -- \
  --stages 5:2m,5:10m,20:2m,20:15m,0:5m --max-vus 400 \
  --ecs-service <cluster>/<service> --aurora-cluster <cluster-id> --commit <deployed sha>
```

The result records requested and achieved iterations per second and dropped iterations. With `--ecs-service` and
`--aurora-cluster` its `infrastructure` section also records, for the same window: desired, running, pending and
load-balancer-healthy task counts sampled every 15 seconds, ECS service events and Auto Scaling activities, CPU
and memory for the service, and connections, database load and CPU for the cluster. These are read-only AWS calls
made with the caller's credentials.

Hold each stage for longer than the scaling policy's evaluation and cooldown periods plus a task's start time, or
the run ends before a scale-out or the recovery after it can be seen. A throwaway tenant isolates data, not
capacity: tasks and the database cluster are shared with everything else on the environment, so run this against
an environment set aside for load testing. Rates the environment cannot absorb break the default limits; that is
the intended result for a capacity test, and `--acceptance` sets limits for a run that expects to shed load.

## Running the pieces by hand

- [k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) on `PATH`.
- A disposable PostgreSQL with `shared_preload_libraries=pg_stat_statements`.
- AgentFlow running against that database with:

  ```bash
  DEV_AUTH_BYPASS=true
  DEV_TENANT_NAME=loadtest
  TENANT=loadtest
  WORKER_MODE=web                    # worker loops share the tenant database and would be counted
  DB_TENANT_REGISTRY_ENABLED=true    # pool checkout metrics are only emitted by the managed registry
  DD_TRACE_ENABLED=true              # enables the DogStatsD client; the runner listens in place of an agent
  DD_AGENT_HOST=127.0.0.1
  DD_DOGSTATSD_PORT=18125
  ANTHROPIC_API_KEY=stub             # chat: the stand-in, and no other provider key set
  ANTHROPIC_API_BASE=http://127.0.0.1:18200
  ```

```bash
uv run python agentflow_core/scripts/db_migrate.py
uv run python benchmarks/load/stub_provider.py --port 18200   # --first-token-ms, --tokens, --token-interval-ms
uv run python -m uvicorn agentflow_core.main:app --port 8021 --workers 1
uv run python benchmarks/load/seed.py --base-url http://127.0.0.1:8021 --manifest /tmp/dataset.json
uv run python benchmarks/load/run.py run --profile read_path --base-url http://127.0.0.1:8021 --dataset /tmp/dataset.json
uv run python benchmarks/load/run.py run --profile chat --base-url http://127.0.0.1:8021 --rate 10 --duration 30s
```

`seed.py` provisions everything the profiles need, including the budget authority, so no profile depends on
another having run first. Locally it gives each conversation its history by running real chat turns against the
stand-in provider (`--turns`, default 3), four conversations at a time: only the turn that owns a conversation may
write its answers, so history cannot be inserted directly. If the stand-in is started with non-default timing, pass
the same values to `run.py` (`--stub-tokens`, `--stub-first-token-ms`, `--stub-token-interval-ms`): the token
count determines the reply the chat check expects.

Compare two results with:

```bash
uv run python benchmarks/load/run.py compare tests/results/load/read_path/<base>.json tests/results/load/read_path/<head>.json
```

Run each commit against a freshly migrated and seeded database. Local result files are keyed by the commit of
the checkout the runner is started from, so start it from the checkout whose server is under test.

## Chat profile

`--rate` is turns per second. Besides the per-turn database work, the `load` section of the result records:

- `chat_prep_*`: stream accepted to run started, AgentFlow's preparation before the model is called.
- `chat_first_token_*`: stream accepted to first reply text.
- `chat_provider_first_token_*`: run started to first reply text, the provider's share. With the stand-in this
  is close to its `--first-token-ms`.
- `chat_completed_rate`: turns whose root call ended successfully with the expected reply.
- `chat_rejected_rate`: turns answered with 503 because streaming or database admission was full.
- `chat_cancelled_rate`, `chat_wrong_answer_rate`: turns that ended for those reasons.

The load phase defaults to 2 turns/s for 60 seconds. `run_local.sh` takes `LOAD_CHAT_RATE` and
`LOAD_CHAT_DURATION`, or `LOAD_CHAT_STAGES`, to size it to the host: one server process next to PostgreSQL, Redis,
the stand-in and k6 needs the cores for it, and once turns arrive faster than they finish, in-flight turns pile up,
preparation and first-token times climb from tens of milliseconds to seconds, and some turns end with a database
capacity error.
That is a result about the host, not the commit. The per-turn counts come from the serial phase and are the same
at any rate.

On a dev-bypass server turns are spread over `--chat-users` identities because streams are capped per user. The
per-turn counts include about a second of end-of-turn work after the stream closes. OpenRouter models cannot be
used for this profile: a streamed turn ends in a missing-cost-receipt error.

## Checkout budget

`checkout_budget.<profile>.json` holds the rule every operation is held to:

- `default_max_checkouts`: the limit for any operation not listed, including routes that do not exist yet.
- `allowed`: operations currently over the default, with the count they are allowed. This is the backlog.
- `uncovered`: routes the read profile has no seeded fixture for.

`run --enforce-budget` fails when an operation takes a whole checkout more than it is allowed, or when a route has
no fixture and is not listed. After reducing an operation's checkouts, or seeding data that makes a route
measurable, regenerate the files with `benchmarks/load/run_local.sh --write-budget 1` and commit them.

The counts are exact for a given dataset, but some routes do more work once other data exists: the usage and trace
routes borrow more connections after chat turns have run. `run_local.sh` always starts from an empty database and
runs the profiles in the same order, so generate and enforce the budgets through it.

The PR job and local preflight use `run_local.sh --enforce-budget --serial-only`. This seeds 51 conversations,
enough to fill the default 50-row page and return a cursor for the next page. Each conversation still has three
real turns against the stand-in provider. The serial measurements use the same routes, sample sizes and budgets
as the full run. Runs with a load phase still seed 200 conversations.

`GET /agents/{agent_id}/context` is allowed 7 and should stay there: one session for the agent's configuration,
assignments and catalogs, one for integration readiness, and the five reads a chat turn's own preparation makes, which
the context runs because it renders the prompt and tools exactly as a turn does. The count does not grow with the
catalog (`tests/integration/test_agent_context.py`).

The chat budget is 56 checkouts per turn, after bounded preparation reads, atomic admission and reuse of the
receipt transaction. The combined changes passed repeated five-turn local profiles at that limit; hosted load
qualification must also pass before merging the final budget change. Before these optimizations, the measured
baseline was 73 locally and 74 on CI. Earlier regressions were bisected to the following PRs:

| PR | Change | Why |
|----|--------|-----|
| #2035 | +2 | Retained child continuation and active-root evidence |
| #2052, #2291, #2562, #2661 | -1 each | Reads removed |
| #2270 | +5 | Helper calls such as titles now succeed with one provider key, so each records its usage (outbox insert and apply, two funder event deliveries, finalization) |
| #2317 | +2 | The budget warning preflight no longer fails, so the end-of-turn warning read now runs |
| #2667 | +5 | Budget warning reads the same fence and user cap as admission, LLM parameter receipts, system prompt use records, the runtime resource catalog, brand overview and callback delivery; the old budget policy, spend, knowledge base and skill list reads went away |

Run-level tool attachment is one bulk catalog read, independent of the number of candidate or selected tools.

## Adding coverage

- A read route reported as uncovered needs an identifier. Add a lookup to `discover_fixtures` in `routes.py` and a
  `path_params` or `query` rule in `routes.json`. If nothing in a fresh tenant provides one, flag the object's cycle
  with `"seed": true` so `seed.py` creates a persistent instance.
- A read route that fails for a reason outside the profile's control (a feature that is not configured, for
  example) is declared in `known_failing` in `acceptance.json` with the status it returns. A different status, or
  a failure that is not declared, fails the run.
- A new object type needs a cycle in `cycles.json`. `{unique}` is distinct per cycle run, other `{name}`
  placeholders come from the fixtures or from an earlier step's `capture`, every step states what it `expect`s
  back, and every cycle must delete what it creates.

## Forks and extensions

A fork or an extension adds routes and object types of its own. Keep those additions in a separate directory and
point `AGENTFLOW_LOAD_OVERLAY` at it, so the files here never need editing and upstream merges stay clean:

- `routes.json`: its `exclude`, `provider_bound` and `path_params` rules are applied before the ones here, and its
  `query` entries are merged in. A `fixtures` map looks up identifiers for the fork's own routes, for example
  `{"widget_id": {"path": "/api/v1/widgets", "items": "widgets", "field": "id"}}`.
- `cycles.json`: extra create/read/update/delete cycles, appended to the ones here.
- `acceptance.json`: per profile, its keys replace the ones here.
- `checkout_budget.<profile>.json`: used instead of the one here, so a fork owns its own exceptions.

## Datadog

`--datadog` sends each per-operation value as an `agentflow.loadtest.*` gauge tagged with `operation`, `git_sha`,
`run_id`, `branch`, `profile` and `env`, and the run-level numbers (throughput, dropped iterations, latency, chat
timings, coverage counts, acceptance violations) as `agentflow.loadtest.run.*`. It needs `DD_API_KEY` and, outside
US1, `DD_SITE`. `datadog_dashboard.json` is a dashboard over those metrics with `git_sha` and `run_id` filters;
import it from the Datadog dashboard list (New Dashboard, Import dashboard JSON).

## CI

`.github/workflows/load-profiles.yml` runs `LOAD_SELF_CHECK=1 run_local.sh --enforce-budget` nightly and on
pushes to the default branch that touch application code, writes a digest to the job summary, and uploads the
results, dataset manifest and logs as an artifact for every run. Pull requests do not run it. It needs no secrets.
The chat profile ramps between 0 and 1 turn/s for 240 seconds there (`LOAD_CHAT_STAGES`), half a turn per second on
average: a steady 1 turn/s outruns the single server process on runner cores. The longer phase keeps 120 turns.
Optional repository settings:

| Setting | Purpose |
| --- | --- |
| `vars.LOAD_PROFILES_RUNNER` | Runner label, when the default is not available |
| `vars.LOAD_PROFILES_CHAT_STAGES` | Chat arrival-rate stages (default: 0 to 1 turn/s and back, six times over 240 s) |
| `vars.LOAD_PROFILES_OVERLAY` | Repo-relative overlay directory, as above |
| `vars.LOAD_PROFILES_ENVIRONMENT` | `env` tag on Datadog metrics (default `ci`) |
| `vars.DD_SITE` | Datadog site (default `datadoghq.com`) |
| `secrets.LOAD_PROFILES_DD_API_KEY` | When set, default-branch runs are sent to Datadog |

The disposable seed includes a database-only retained-source inventory fixture. It exercises
`GET /api/v1/knowledge-bases/{knowledge_base_id}/sources` without embeddings or object-storage calls.
The fixture is explicitly recorded in the dataset manifest; it does not prove original-file storage.
Brand media and font reads, original downloads and cached slide previews require object storage and are provider-bound. They are
validated separately by the brand library, original-file and slide-preview API suites, rather than treated as
unconfigured routes in this database-only load profile. This profile does not measure preview latency.

The seeded KB catalog and source inventory each have a two-checkout budget: catalog data plus
one batched agent-assignment lookup, and authorized KB lookup plus one source-inventory query,
respectively. Both are independent of returned row count. The first local fixture run measured
two checkouts and two queries for both routes, with all 30 load requests per route successful.

The disposable seed also creates one database-only attachment metadata fixture in an
API-owned conversation. It measures `GET /api/v1/attachments/{file_id}/metadata`
without parsing content or reading object storage. Its ID is recorded as
`attachment_metadata_id` in the dataset manifest. It provides no original-file bytes;
content, excerpt and download routes retain their separate coverage requirements.
The first local read-profile run measured one checkout per metadata request with
all requests successful; it stays within the existing default budget.

The seed reuses an existing tenant icon or uploads a small PNG through the icon API.
Its `icon_asset_id` is recorded in the dataset manifest and discovered from `/api/v1/icons`,
so `GET /api/v1/icons/{asset_id}/image` is measured against the default checkout budget.
The image bytes live in PostgreSQL; no object-storage fixture or route exclusion is needed.

The usage-metrics endpoint executes 29 queries for finite ranges: 28 dashboard queries plus
one aggregate query for all four previous-period headline comparisons. This count is independent
of returned users, agents and events; query concurrency is capped at four. Managed tenant admission
holds one lease per query (29 checkouts); plain pooled sessions bundle up to two queries (15
checkouts). All-history requests omit the comparison query and use 28 queries, with 28 managed
checkouts or 14 plain-pool checkouts. The load budget permits at most 29 checkouts.

The chat budget is 54 checkouts per completed stand-in turn. PostgreSQL root-turn ownership
(`docs/root-turn-ownership.md`) adds four checkouts to every uncontended turn, independent of history size:
acquiring the lease, which binds the turn's run in the same transaction; reloading the conversation after
acquisition so history reflects every earlier turn; enriching the already admitted user message; and releasing
the lease. Admission only moves the sequence reservation and user-message insert ahead of acquisition, and write
fences reuse their caller's transaction. A contended turn adds one acquisition attempt per poll while it waits. Background
turns add nothing to an ordinary chat turn: receipt state is read in the acquisition transaction and written only
when the turn's input held a receipt, inside the run's own finalization transaction.
The run-level resource catalog (`runtime_resource_catalog`, bound once per run) adds one read, independent of
the number of assigned tools, skills or artifacts.

The eval fixture is a cancelled run created and cancelled before sampling, with no candidate or judge
provider calls. It supplies the saved question-set/run IDs, and the tool catalog supplies a real mock
editor ID. Nonempty eval list/detail/report and mock-template reads each take two checkouts, independent
of the number of questions or attempts: list plus count, run plus batched metrics, or tool catalog plus
saved-result lookup. The eval fixture runs only for the local dev-bypass database with the disposable-run
marker set by `run_local.sh`; ordinary and API-only seed targets retain their behavior.

Provisioning sends `Prefer: respond-async`. Servers with the opt-in control-plane worker enabled return 202;
the harness records the operation ID and polls its same-tenant operator status before seeding. A legacy or
worker-disabled server may ignore the preference and return the existing synchronous 200 result. Failed,
superseded or timed-out operations leave the tenant ledger in `provisioning`, with its operation ID when known.
Inspect the durable operation before retrying or deleting a pending tenant. Active provisioning holds the same
lifecycle lock as teardown, so DELETE returns 409 while that worker is live; stop/drain or finish it first.
