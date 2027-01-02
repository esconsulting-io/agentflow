"""Registry of every boolean environment flag (rulebook CFG-4, roadmap C28).

Each flag declares what kind of switch it is. A ``rollout`` flag records a hosted fleet's position in a cutover and
must name the release by which it is removed (the end state becomes the only behaviour). Its remove-by release must
stay ahead of the package version: when a release reaches it, ``tests/unit/config/test_flag_registry.py`` fails until
the flag is removed or its deadline is moved with a reason.

Kinds:
- ``rollout``: a temporary cutover or compatibility position. Needs ``remove_by``.
- ``operational``: a permanent per-process toggle an operator sets (which workers run, capture on/off).
- ``capability``: a permanent product capability a deployment opts into or out of.
- ``development``: a local or test convenience; production-like environments refuse or ignore it.
- ``vendor``: read by a third-party SDK (Datadog, LiteLLM) under its own name.

Per-tenant behaviour is tenant data, not a process flag: do not add a flag whose value would differ by tenant.
This module is a leaf: it imports nothing first-party, so ``config.settings`` and tests can both read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

FlagKind = Literal["rollout", "operational", "capability", "development", "vendor"]

# Default deadline for the rollout flags registered when the registry was introduced (package version 0.8.0,
# 2026-12-07; one minor release per weekday). Move a flag's deadline only with a written reason.
# Retain rollback controls through 0.35 pending cutover verification. Both consumers need evidence of approval recovery
# with old workers drained, scope partitioning and snapshot writes, managed catalog sync, and migration off
# legacy M2M and raw credentials with declared integration permissions and shared actions.
_INITIAL_ROLLOUT_DEADLINE = "0.36.0"


@dataclass(frozen=True)
class Flag:
    kind: FlagKind
    reason: str
    remove_by: str | None = None

    def __post_init__(self) -> None:
        if (self.kind == "rollout") != (self.remove_by is not None):
            raise ValueError("rollout flags, and only rollout flags, declare remove_by")


FLAGS: dict[str, Flag] = {
    # --- rollout and compatibility positions -------------------------------------------------------------------
    "AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED": Flag(
        "rollout",
        "durable dispatch waits for background approvals; on once every reader/worker supports them",
        _INITIAL_ROLLOUT_DEADLINE,
    ),
    "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED": Flag(
        "rollout", "durable foreground approvals cutover", _INITIAL_ROLLOUT_DEADLINE
    ),
    "AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED": Flag(
        "rollout", "capture of new approval phases for foreground step recovery", _INITIAL_ROLLOUT_DEADLINE
    ),
    "AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED": Flag(
        "rollout", "linked successor checkpoints; older reconcilers must be gone first", _INITIAL_ROLLOUT_DEADLINE
    ),
    "LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED": Flag(
        "rollout",
        "per-piece request snapshot manifests; on once every pod in the environment reads manifests",
        _INITIAL_ROLLOUT_DEADLINE,
    ),
    "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": Flag(
        "rollout", "legacy direct machine-to-machine authentication path", _INITIAL_ROLLOUT_DEADLINE
    ),
    "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED": Flag(
        "rollout",
        "gate tools on declared integrations instead of the legacy availability path",
        _INITIAL_ROLLOUT_DEADLINE,
    ),
    "AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED": Flag(
        "rollout", "shared integration actions cutover", _INITIAL_ROLLOUT_DEADLINE
    ),
    "AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED": Flag(
        "rollout",
        "startup catalog sync until release and provisioning own catalog convergence",
        _INITIAL_ROLLOUT_DEADLINE,
    ),
    "RUNTIME_SCOPE_PARTITIONING_ENABLED": Flag(
        "rollout", "runtime scope partitioning cutover", _INITIAL_ROLLOUT_DEADLINE
    ),
    "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED": Flag(
        "rollout", "operator confirmation that pre-partitioning work drained", _INITIAL_ROLLOUT_DEADLINE
    ),
    "SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED": Flag(
        "rollout",
        "compatibility switch for sandboxed reads of raw integration credentials (use integration.client)",
        _INITIAL_ROLLOUT_DEADLINE,
    ),
    # --- operational ---------------------------------------------------------------------------------------------
    "USAGE_METRICS_SHARED_GATE": Flag("operational", "share one metrics-report session gate per tenant database"),
    "MCP_TOKEN_REFRESH_WORKER_ENABLED": Flag("operational", "run the MCP OAuth token refresh worker in this process"),
    "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED": Flag(
        "operational", "run the MCP tool projection refresh worker in this process"
    ),
    "LLM_REQUEST_SNAPSHOT_ENABLED": Flag("operational", "durable capture of assembled LLM requests"),
    "AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED": Flag(
        "operational", "queue tenant provisioning and run its worker (API and workers together)"
    ),
    "AGENTFLOW_ALLOW_NO_DATABASE": Flag("operational", "health/docs-only startup with no database"),
    "AGENTFLOW_SLEEP_TIME_ENABLED": Flag("operational", "containment switch for memory and Wiki maintenance spend"),
    "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED": Flag(
        "operational", "containment switch for resuming newly active conversations' maintenance"
    ),
    "AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED": Flag(
        "operational", "evidence-based reconciliation of interrupted maintenance claims"
    ),
    # --- capability ----------------------------------------------------------------------------------------------
    "LLM_BUDGET_PER_USER_ENABLED_DEFAULT": Flag("capability", "default for per-user LLM budgets on new tenants"),
    "AGENTFLOW_DEFAULT_CONTENT_ENABLED": Flag("capability", "load the bundled default agents, tools and prompts"),
    "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED": Flag("capability", "load bundled content packs under content_packs/"),
    "CUSTOMER_TOOLKITS_ENABLED": Flag("capability", "tenant-managed customer toolkit endpoints"),
    "ANTHROPIC_PRIOR_TURN_CACHE": Flag("capability", "extra Anthropic cache breakpoint on prior history"),
    "AGENT_MCP_SERVER_ENABLED": Flag("capability", "serve opted-in agents as MCP servers"),
    "DECISION_INBOX_ENABLED": Flag("capability", "personal decision inbox over REST and MCP"),
    # --- development ---------------------------------------------------------------------------------------------
    "AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL": Flag("development", "plain-http run-completion callbacks for local use"),
    "AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED": Flag("development", "deterministic sales dataset tools"),
    "S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT": Flag("development", "local S3-compatible endpoints without hardening APIs"),
    "DEV_AUTH_BYPASS": Flag("development", "unauthenticated requests act as the mock dev user"),
    "LOCAL_DEVELOPMENT": Flag("development", "local-only conveniences (CORS regex, local session key)"),
    # --- vendor --------------------------------------------------------------------------------------------------
    "LITELLM_DEBUG": Flag("vendor", "LiteLLM debug logging"),
    "DD_TRACE_ENABLED": Flag("vendor", "Datadog APM tracing and DogStatsD metrics"),
    "DD_LLMOBS_ENABLED": Flag("vendor", "Datadog LLM Observability"),
    "DD_LLMOBS_CAPTURE_CONTENT": Flag("vendor", "raw prompt/tool content in Datadog LLM Observability spans"),
}
