# Guardrail provider deadlines

Structured verdicts use one strict JSON schema across agents, tenants and cadence
changes. Active policy IDs stay in the evaluator prompt and are checked again
against each returned verdict. Optional thinking is disabled for these small
classifications; models that require reasoning use their lowest supported effort.

Amazon Bedrock can take approximately 90 seconds to compile a new structured-output
grammar. Its [structured-output documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html)
recommends a client read timeout of at least 120 seconds. Identical schemas from
the same account reuse a grammar cached for 24 hours. Reusing the schema reduces
compilations; it does not guarantee that the first call is warm.

| Evaluation | Provider timeout environment variable | Default |
| --- | --- | --- |
| Background structured verdict, prompt or response | `GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS` | 120 seconds |
| Blocking verdict, prompt or response | `GUARDRAIL_LLM_TIMEOUT_SECONDS` | 15 seconds |
| Dedicated policy-native primary attempt | `GUARDRAIL_LLM_TIMEOUT_SECONDS` | 15 seconds |

A strict-schema fallback after a policy-native failure uses the caller's
structured-verdict budget. A mixed background/blocking evaluation conservatively
uses the blocking budget. Direct policy evaluations default to that short budget
unless the caller explicitly supplies another one. Model reachability probes keep
their existing 15-second timeout and may therefore fail for a cold provider grammar;
they do not warm or establish runtime readiness as part of deployment.

Both settings require a positive integer and take effect after process restart.
Setting the background value below 120 explicitly trades cold-schema tolerance
for an earlier failed-open outcome. A blocking guardrail can still fail closed on
a cold schema; this change does not extend the interactive blocking wait.

Each guardrail's execution mode determines what users see during an evaluator outage. A blocking prompt check stops the turn before the agent runs. A blocking response check withholds the draft answer. A background check allows the conversation to proceed and records the evaluation failure. A completed background check can still replace a prompt or remediate a published response according to the guardrail configuration.

The conversation review records the stage, mode, outcome and redacted error. In Datadog, `guardrails.evaluation_failed` counts failures by `stage`, `execution_mode` and `outcome`. For alerting on unevaluated traffic, filter on `outcome:failed_open` and group by tenant or deployment. Use `outcome:failed_closed` to track interruptions users encounter. Check the provider and budget admission records for the affected runs.

Render the deployment monitor with `python -m scripts.manage_datadog_monitors --family guardrails --dry-run
--deployment INSTALLATION --env ENVIRONMENT --service CHAT_SERVICE` on one command line. It warns at one failure
and alerts at five within ten minutes for the same tenant, stage and outcome. Verify the service emits the
deployment, env and service tags before installation. Use `DATADOG_AGENTFLOW_GUARDRAIL_ALERT_ROUTE` for the
notification destination. The monitor CLI supports the same validate and apply modes as background maintenance.

Before adoption, exercise clear, caution and blocking outcomes with the configured
provider. Compare cold first-turn and warm follow-up guardrail traces separately
from the main chat stream. Check completion versus timeout/failed-open outcomes,
reasoning controls, token usage and late-verdict supersession. A mocked provider
test establishes request contracts, not live classification quality or capacity.


## Catalog initialization without an eligible evaluator

Bootstrap leaves a built-in out of catalog convergence when the tenant has no eligible evaluator model.
`GET /api/v1/guardrails?include_unavailable=true` still lists that code-defined entry, with
`catalog_unavailable_reason="not_initialized"`, `available=false`, `editable=false`, and `model=null`.
Its detail response refines the reason to `no_evaluator_model` when the current tenant model choices are empty.
Normal lists retain their existing available-only default. These responses do not create database rows or select
an unauthorized model; updates and new assignments to an uninitialized entry return `409 guardrail_unavailable`.

A persisted guardrail is different: bootstrap preserves its existing model, availability and assignments when model
configuration becomes unusable. Its configured blocking/background failure behavior above remains in force.
The catalog reason is an initialization diagnostic, not a live provider health indicator. Do not turn off an
assigned guardrail to hide a configuration or provider failure.

After repairing tenant model configuration and credentials, run the normal tenant bootstrap/catalog convergence
with that tenant's deployment configuration (`TENANT` and `DATABASE_URL` bound to the intended database), for example
`uv run python scripts/sync_system_catalog.py`. This command converges the full system catalog; review its normal
bootstrap effects before running it. Re-read the guardrail detail to verify that the reason is null and its evaluator
model is in `available_models`. No schema migration, automatic model repair, or deployment is performed by catalog GET.


The reserved-attribution-name audit after required bootstrap steps remains advisory and does not gate tenant
startup. A failed audit leaves `BootstrapResult.reserved_name_collisions` unknown (`None`), logs
`tenant_bootstrap.reserved_name_report_failed` with the error class, and reports an unknown count in the bootstrap
summary. A successful empty audit reports zero. Failure does not rename agents or change guardrail execution.
