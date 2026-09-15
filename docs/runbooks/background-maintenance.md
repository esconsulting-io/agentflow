# AgentFlow background-maintenance alerts

AgentFlow ships these monitor definitions with the runtime telemetry they describe. Each deployment installs them
with its own deployment name, Datadog `env` and `service` tags, notification route, and short-lived CI credentials.
Application workers do not need permission to manage monitors.

The monitors aggregate outcomes rather than forwarding every error log. Silence is healthy when no maintenance is
due, so they never alert on missing data.

## Install or update

First configure the deployment's Datadog Agent with a stable `deployment:<installation>` tag (for example through
`DD_TAGS`) so it enriches both worker logs and DogStatsD metrics. Then verify that the target AgentFlow version emits
`agentflow.sleep_time_memory`,
`agentflow.sleep_time_wiki_curation`, `agentflow.maintenance_budget.exhausted`, and
`agentflow.sleep_time_maintenance.stuck_claims` with `deployment`, `env`, `service`, and `tenant` tags. The installer
includes all three deployment identity tags in every query, preventing two installations in one Datadog account from
evaluating each other's telemetry.

```bash
uv run python scripts/manage_datadog_monitors.py \
  --dry-run \
  --deployment=<installation> \
  --env=<datadog-environment> \
  --service=<worker-service>

DATADOG_API_KEY=... \
DATADOG_APP_KEY=... \
DATADOG_AGENTFLOW_BACKGROUND_ALERT_ROUTE='@<notification-route>' \
uv run python scripts/manage_datadog_monitors.py \
  --apply \
  --telemetry-verified \
  --deployment=<installation> \
  --env=<datadog-environment> \
  --service=<worker-service>
```

The command validates every definition before changing any monitor. It creates or updates monitors by stable managed
ID. Definitions removed from a later AgentFlow release are reported for explicit cleanup and are never auto-deleted.

Run this command from each deployment pipeline after deploying the compatible AgentFlow release. A deployment repo
therefore owns only its target values, secret injection, and notification route; the alert logic remains versioned
with AgentFlow core.

## Triage

1. Confirm the deployment, environment, outcome, and tenant in the alert.
2. Compare the error window with recent AgentFlow deployments.
3. Check whether provider usage is still increasing under the `Maintenance` attribution bucket. Do not infer spend
   from worker log volume alone.
4. For `maintenance_budget.exhausted`, leave user chat running. The workload gate defers maintenance without consuming
   its claim. Verify monthly Maintenance usage before changing the cap.
5. For stuck claims, do not manually replay work from age alone. Reconciliation requires settled-provider evidence or
   proof that dispatch never started.

## Emergency containment

If errors are sustained and paid calls are still increasing, disable sleep-time scheduling for the affected
deployment. Record the containment window and retain failed samples for diagnosis. Restore with a small scan limit
after the cause is fixed.
