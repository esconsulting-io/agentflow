# Budget local lab

The budget lab runs budget correctness checks without cloud services. It starts
a fresh PostgreSQL database, transaction-mode PgBouncer, persistent Redis, and a
deterministic billable-provider fake on a Docker network that denies external
egress. Every run migrates a clean database to the current head and removes its
named containers, network, and volumes on exit.

## Integration gate

```bash
make test-budget-integration
```

This runs the real PostgreSQL/Redis policy store, Redis escrow, reporting,
scoped override, runtime-session, and usage-outbox suites. It is the local
correctness gate to run before the accounting profile or any customer
composition.

## Accounting profile

```bash
scripts/run_budget_lab.sh accounting <scenario>
```

`scripts/manual/budget_load/lab.py` drives evaluation runs and `/api/v1/llm/chat`
calls through real API and worker processes and checks every financial
invariant against PostgreSQL attempt evidence, the Redis funder and user
counters, the controlled provider's request log, and the public API reports.
Scenarios: `smoke`, `matrix`, `ledger`, `load`, `kill`, `rpm`,
`user-cap-eval`, `funder-lost`, `withdrawn`. The former `fresh-unestimated`
scenario is retired: every supported catalog model now has reviewed pricing, so
it has no real target, and an invented model would only exercise model
validation.

Both commands reject proxy use, verify external egress is unavailable, and use
an isolated Redis database. They never publish an image, change a source lock,
contact a model provider, or deploy an application.

## Compare a dedicated provider account with the ledger

For a closed UTC day, run the following from the Core checkout with the tenant database configured.
The OpenAI project or Anthropic workspace must be dedicated to the selected AgentFlow billing scope.
A shared provider account requires an allocation across all its consumers before its invoice can be compared.

```bash
uv run python agentflow_core/scripts/reconcile_provider_costs.py --tenant TENANT --provider openai \
    --provider-scope PROJECT_ID --billing-scope-id BILLING_SCOPE_ID --day YYYY-MM-DD
```

Supply the read credential through `OPENAI_ADMIN_KEY`. For Anthropic, select `--provider anthropic`,
pass the workspace ID and supply `ANTHROPIC_ADMIN_KEY`. The command reads one UTC day of immutable usage
and its linked adjustments, including later corrections. Its JSON reports the signed difference in USD.
For daily operation, schedule this command once per enrolled scope after the provider closes its UTC billing day. Omitting `--day` selects yesterday in UTC. The default alert threshold is zero. Set `--alert-threshold-percent` to tolerate a percentage of the absolute provider bill. Any nonzero ledger difference against a zero bill alerts. JSON retains the exact delta and `status` even below threshold. Exit code 0 indicates a comparison with activity within tolerance. Exit code 3 indicates drift above tolerance. Exit code 4 means both totals are zero and there were no ledger events to verify the mapping. Failed reads and invalid arguments use exit codes 1 and 2.
A daily total cannot identify which individual request needs a correction.

To enable the built-in daily check, mount an operator-owned JSON file and set
`AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE` to its path in the Core bootstrap and worker processes.

```json
[{"tenant":"example","provider":"openai","billing_scope_id":"example-ledger-scope","provider_scope":"proj_example","alert_threshold_percent":"1"}]
```

Each provider project, workspace or Bedrock tag must map to exactly one ledger scope for that provider.
Restart processes after changing the file. Tenant bootstrap seeds the job for mapped tenants at noon UTC.
The reporting and general workers can both claim the same scheduled job. Supply the provider billing
credential to each eligible worker, using the AWS credential chain for Bedrock. Tenant job configuration
cannot select a provider account. Removing a mapping stops outbound reads for that account after restart.
Successful occurrences retain the comparison in the job execution result. A difference above the threshold
emits the Datadog counter `billing.provider_reconciliation.alert` and a warning. A provider read failure marks
the occurrence failed after the other scopes have been checked. Rerun the CLI with `--day` to check a missed
day or a provider bill finalized after the scheduled check.


For Bedrock, select `--provider bedrock` and pass the value of the activated AWS cost allocation tag
`agentflow-billing-scope`. Use a value applied exclusively to all billable inference for the selected scope,
including any Marketplace charges. The command uses the AWS SDK credential chain and reads Cost Explorer
unblended USD. A missing tag group or an estimated billing day cannot establish a final comparison.
