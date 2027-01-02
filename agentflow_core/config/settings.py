"""
Application configuration.
Constants are defined BEFORE imports to avoid circular dependencies.
"""

import math
import os
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_core import PydanticUseDefault
from pydantic_settings import NoDecode, SettingsConfigDict

from agentflow_core._legacy_names import runtime_name
from agentflow_core.config.agent_mcp_login import check_agent_mcp_login_settings
from agentflow_core.config.auth_settings import (
    AuthSettings,
    check_renamed_auth_settings,
    resolve_claim_names,
    validate_auth_configuration,
)
from agentflow_core.config.auth_static import static_key_issuer
from agentflow_core.config.env_types import StrictEnvBool, env_bool as _env_bool
from agentflow_core.config.master_key import parse_master_key

# Load .env before any module-level os.environ reads so required vars defined
# in the .env file are visible to settings constants below.
load_dotenv()

_HOSTNAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
# The same names framework.database_endpoint.validate_tenant_name accepts unchanged.
_TENANT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")

# Set this as early as possible in the application lifecycle
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def _int_env(name: str, default: int, *, ge: int, le: int | None = None) -> int:
    """Read an integer environment setting held to ``ge`` (and ``le``); unset is ``default``, a bad value fails fast."""
    raw = os.getenv(name)
    if raw is None:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer") from None
    if value < ge:
        raise ValueError(f"{name} must be a positive integer" if ge == 1 else f"{name} must be at least {ge}")
    if le is not None and value > le:
        raise ValueError(f"{name} must be at most {le}")
    return value


def _positive_int_env(name: str, default: str) -> int:
    """Read a positive integer environment setting, failing fast on bad values."""
    return _int_env(name, int(default), ge=1)


def _bounded_positive_int_env(name: str, default: str, *, maximum: int) -> int:
    """Read a positive integer capped by a code-owned operational safety limit."""
    return _int_env(name, int(default), ge=1, le=maximum)


def _optional_positive_int_env(name: str) -> int | None:
    """Read an opt-in positive limit; unset or ``0`` means off (``None``), and a negative value fails fast."""
    value = _int_env(name, 0, ge=0)
    return value or None


def _float_env(
    name: str, default: float, *, gt: float | None = None, ge: float | None = None, le: float | None = None
) -> float:
    """Read a finite float environment setting within its bounds; unset is ``default``, a bad value fails fast."""
    raw = os.getenv(name)
    if raw is None:
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if gt is not None and value <= gt:
        raise ValueError(f"{name} must be greater than {gt:g}")
    if ge is not None and value < ge:
        raise ValueError(f"{name} must be at least {ge:g}")
    if le is not None and value > le:
        raise ValueError(f"{name} must be at most {le:g}")
    return value


def _positive_finite_float_env(name: str, default: str) -> float:
    """Read a finite positive setting before creating budgets, timers, or retry loops."""
    try:
        return _float_env(name, float(default), gt=0.0)
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite float greater than 0") from exc


def _optional_deadline_seconds_env(name: str) -> float | None:
    """Read an opt-in deadline in seconds; unset, empty, or ``0`` means no deadline.

    A negative or non-finite value is a typo rather than a choice, so it fails
    fast instead of silently becoming "no deadline" or "expire immediately".
    """
    if not os.getenv(name):
        return None
    try:
        value = _float_env(name, 0.0, ge=0.0)
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite number of seconds, or 0 to disable") from exc
    return value or None


# A tenant-specific app host spells its tenant label as this placeholder; the
# current_conversation block fills it from authenticated runtime context.
WEB_BASE_URL_TENANT_PLACEHOLDER = "{tenant}"


def _validate_web_base_url(raw: str | None) -> str | None:
    """Read the externally reachable web app origin used to build conversation deep links."""
    name = "AGENTFLOW_WEB_BASE_URL"
    if raw is None:
        return None
    if raw != raw.strip():
        raise ValueError(f"{name} must not contain surrounding whitespace")
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ValueError(f"{name} must be a valid URL origin") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{name} must be an absolute http(s) origin without userinfo, path, query, or fragment")
    if ("{" in raw or "}" in raw) and (
        raw.count(WEB_BASE_URL_TENANT_PLACEHOLDER) != 1
        or WEB_BASE_URL_TENANT_PLACEHOLDER not in hostname.split(".")
        or "{" in raw.replace(WEB_BASE_URL_TENANT_PLACEHOLDER, "")
        or "}" in raw.replace(WEB_BASE_URL_TENANT_PLACEHOLDER, "")
    ):
        raise ValueError(
            f"{name} allows one {WEB_BASE_URL_TENANT_PLACEHOLDER} placeholder as a complete hostname label"
        )
    return raw


# ============ LLM CALLS ============
# Framework code names no model: every LLM call resolves its model through the
# tenant model waterfall (explicit choice -> tenant Default model -> cheapest
# enabled model with the call's capabilities). Temperature has no default: an
# unset temperature is omitted so the provider default applies.
DEFAULT_GUARDRAIL_REQUEST_TIMEOUT = _positive_int_env("GUARDRAIL_LLM_TIMEOUT_SECONDS", "15")
DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT = _positive_int_env("GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS", "120")


def _goal_feature_tenant_allowlist_env() -> frozenset[str] | None:
    """Read the tenants allowed to use goals; ``None`` (unset) means every tenant may use them."""
    name = "GOAL_FEATURE_TENANT_ALLOWLIST"
    raw = os.getenv(name)
    if raw is None:
        return None
    tenants = raw.split(",")
    if any(not tenant or tenant != tenant.strip() for tenant in tenants):
        raise ValueError(f"{name} must be a comma-separated list of exact tenant names when set")
    if len(set(tenants)) != len(tenants):
        raise ValueError(f"{name} cannot contain duplicate tenant names")
    return frozenset(tenants)


GOAL_FEATURE_TENANT_ALLOWLIST = _goal_feature_tenant_allowlist_env()
GOAL_CONTINUATION_STALE_AFTER_SECONDS = _int_env("GOAL_CONTINUATION_STALE_AFTER_SECONDS", 7 * 24 * 60 * 60, ge=1)
GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS = _int_env("GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS", 300, ge=0)
GOAL_CONTINUATION_RECONCILE_LIMIT = _int_env("GOAL_CONTINUATION_RECONCILE_LIMIT", 25, ge=1)
GOAL_ATTENTION_NUDGE_AFTER_SECONDS = _int_env(
    "GOAL_ATTENTION_NUDGE_AFTER_SECONDS", GOAL_CONTINUATION_STALE_AFTER_SECONDS, ge=1
)
GOAL_ATTENTION_REMINDER_AFTER_SECONDS = _int_env("GOAL_ATTENTION_REMINDER_AFTER_SECONDS", 2 * 24 * 60 * 60, ge=1)
GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS = _int_env("GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS", 3 * 24 * 60 * 60, ge=1)
ASYNC_STALE_RECOVERY_MAX_ATTEMPTS = _positive_int_env("ASYNC_STALE_RECOVERY_MAX_ATTEMPTS", "3")
GOAL_BACKGROUND_JOB_MAX_ATTEMPTS = _positive_int_env("GOAL_BACKGROUND_JOB_MAX_ATTEMPTS", "3")
GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS = _positive_int_env("GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS", "3600")
GOAL_MAX_BACKGROUND_TURNS_PER_DAY = _positive_int_env("GOAL_MAX_BACKGROUND_TURNS_PER_DAY", "20")
GOAL_MAX_BACKGROUND_TURNS_TOTAL = _positive_int_env("GOAL_MAX_BACKGROUND_TURNS_TOTAL", "200")


# ============ CONCURRENCY DEFAULTS ============
DEFAULT_CONCURRENCY_LIMIT = 10  # asyncio.Semaphore bound for parallel I/O
# Actual tool operations share these caps across all branches of a root and
# across roots in a tenant. Redis coordinates API/background worker replicas.
if "AGENTFLOW_MAX_CONCURRENT_TOOLS" in os.environ:
    raise ValueError("AGENTFLOW_MAX_CONCURRENT_TOOLS is retired; configure TOOL_ROOT_CONCURRENCY_LIMIT")
SUB_AGENT_MAX_DEPTH = _positive_int_env("SUB_AGENT_MAX_DEPTH", "4")
TOOL_ROOT_CONCURRENCY_LIMIT = _positive_int_env("TOOL_ROOT_CONCURRENCY_LIMIT", "10")
TOOL_TENANT_CONCURRENCY_LIMIT = _positive_int_env("TOOL_TENANT_CONCURRENCY_LIMIT", "40")
TOOL_CONCURRENCY_WAIT_SECONDS = _positive_int_env("TOOL_CONCURRENCY_WAIT_SECONDS", "30")
# Candidate executions at once per tenant per process, shared in fair turns by all of its evaluation runs. Provider
# calls also obey LLM_CONCURRENCY_LIMIT and user, tenant and run budget admission.
EVALUATION_CANDIDATE_CONCURRENCY_LIMIT = _positive_int_env("EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", "8")
# Judge executions at once per tenant per process, shared in fair turns by all of its evaluation runs; also bounds
# each run's scoring handoff queue.
EVALUATION_JUDGE_CONCURRENCY_LIMIT = _positive_int_env("EVALUATION_JUDGE_CONCURRENCY_LIMIT", "4")
# Wall-clock limit on one evaluation candidate or judge chat, including delegated sub-agents.
# On expiry the harness cancels the chat and records the attempt as ``evaluation_timeout``.
AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS = _positive_int_env("AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS", "600")

# ============ TOOL THREADPOOL SIZING ============
# Blocking sync tools run on threads so they don't pin the event loop. They
# must NOT share the asyncio default ThreadPoolExecutor (min(32, cpu+4) ≈ 8–12
# threads on prod), which is also used by run_with_timeout and every other
# run_in_executor(None, …): ~12 concurrent blocking sync tools (any tenant)
# would starve all other offloaded work, causing unrelated requests to spend
# timeout budget while queued behind tools. The pool is app-owned, generously
# sized, and shut down with the application. Bounding it is also the err#3
# mitigation: sync tools run on uncancellable threads, so a
# finite pool caps how many leaked/abandoned tool threads can accumulate
# across cancel/timeout (a best-effort bound — threads are never forcibly
# killed).
TOOL_THREADPOOL_MAX_WORKERS = _positive_int_env("TOOL_THREADPOOL_MAX_WORKERS", "96")
# The asyncio default executor (asyncio.to_thread, run_in_executor(None, ...)), set at startup instead of the
# implicit min(32, cpu + 4).
DEFAULT_EXECUTOR_MAX_WORKERS = _positive_int_env("DEFAULT_EXECUTOR_MAX_WORKERS", "32")
# The dedicated pool for blocking S3 SDK calls, so long transfers can't starve the default executor.
S3_EXECUTOR_MAX_WORKERS = _positive_int_env("S3_EXECUTOR_MAX_WORKERS", "16")

# ============ TIMEOUT AND RETRY CONFIGURATIONS ============
DEFAULT_EXECUTABLE_TIMEOUT = 300  # 5 minutes — base Executable class default
DEFAULT_TOOL_TIMEOUT = 300  # 5 minutes
DEFAULT_LLM_TIMEOUT = 300  # Stream-open timeout and outer bound on retrying before visible output.

# Long-running artifact tools have larger tool-level execution budgets but still
# use the shared LiteLLM service underneath. Keep the global provider request
# timeout short for normal chat while letting those tools opt into a larger
# per-request window.
LLM_LONG_TOOL_REQUEST_TIMEOUT = _positive_finite_float_env("LLM_LONG_TOOL_REQUEST_TIMEOUT", "240")

# After the first chunk, each subsequent gap has its own idle timeout. A
# continuously progressing stream can outlive DEFAULT_LLM_TIMEOUT.
# On the Responses path the gap is measured between *raw Responses events*,
# not adapted chunks — the stream adapter legitimately consumes events for
# long stretches without yielding (tool-call argument accumulation, reasoning
# without summary text), and that silence is not a stall.
# Distinct from (and much smaller than) the 300s stream-open timeout, but large
# enough to absorb the bursty token cadence of tool-heavy generations.
LLM_STREAM_IDLE_TIMEOUT = _positive_finite_float_env("LLM_STREAM_IDLE_TIMEOUT", "60")

# Separate, larger budget for the gap *before the first chunk* — the window
# where the provider is doing server-side work that emits nothing on the wire
# (o-series high reasoning effort, large Anthropic extended-thinking blocks,
# long tool-planning preambles). Applying the tight inter-chunk
# ``LLM_STREAM_IDLE_TIMEOUT`` here would abort legitimate long reasoning, so
# the pre-first-chunk wait gets its own, more generous bound. Still finite so
# a provider that never responds at all can't pin a slot indefinitely.
LLM_STREAM_FIRST_CHUNK_TIMEOUT = _positive_finite_float_env("LLM_STREAM_FIRST_CHUNK_TIMEOUT", "300")
# Total receipt collection after a consumer exits; a chatty provider cannot renew this deadline.
LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT = _positive_finite_float_env("LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT", "5")
# Request timeout (seconds) for the process-wide LiteLLMService.
LITELLM_TIMEOUT = _positive_int_env("LITELLM_TIMEOUT", str(math.ceil(LLM_STREAM_FIRST_CHUNK_TIMEOUT)))
LITELLM_DEBUG = _env_bool("LITELLM_DEBUG", default=False)

# The active retry owner handles transient opens and releases capacity before backoff.
# Explicit Retry-After takes precedence over jitter. The total window limits when a new
# attempt may start; each provider call also has its own request and stream deadlines.
LLM_STREAM_RETRY_MAX_ATTEMPTS = _positive_int_env("LLM_STREAM_RETRY_MAX_ATTEMPTS", "3")
LLM_STREAM_RETRY_BASE_DELAY = _positive_finite_float_env("LLM_STREAM_RETRY_BASE_DELAY", "0.5")
LLM_STREAM_RETRY_BACKOFF_FACTOR = _positive_finite_float_env("LLM_STREAM_RETRY_BACKOFF_FACTOR", "2.0")
LLM_STREAM_RETRY_MAX_DELAY = _positive_finite_float_env("LLM_STREAM_RETRY_MAX_DELAY", "8.0")
LLM_STREAM_RETRY_MAX_TOTAL = _positive_finite_float_env("LLM_STREAM_RETRY_MAX_TOTAL", "30.0")

if LLM_STREAM_RETRY_BASE_DELAY > LLM_STREAM_RETRY_MAX_DELAY:
    raise ValueError("LLM_STREAM_RETRY_BASE_DELAY must be at most LLM_STREAM_RETRY_MAX_DELAY")
if LLM_STREAM_RETRY_BACKOFF_FACTOR < 1:
    raise ValueError("LLM_STREAM_RETRY_BACKOFF_FACTOR must be at least 1")

# ============ LLM CONCURRENCY ============
# Local chat/Responses provider capacity. Each tenant can use up to half (rounded up).
# Durable jobs and bulk chat share the remaining half and leave one tenant slot for
# foreground traffic. Limits of one permit allow both kinds of work serially.
DEFAULT_LLM_CONCURRENCY_LIMIT = _positive_int_env("LLM_CONCURRENCY_LIMIT", "30")
# Usage-budget reads and durable usage writes share each tenant's SQLAlchemy
# pool with request traffic. Keep their independent admission limit below the
# tenant admission limit (default 11; pool_size=1, max_overflow=10) so batch fan-out
# cannot consume every checkout slot. 2 was sized against a spend read that
# scanned the tenant-month of llm_usage_events and held its slot for the whole
# scan; the tenant_month_spend counter makes it a primary-key lookup, so a slot
# is now held briefly enough to admit more of them without starving requests.
DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY = _positive_int_env("LLM_ACCOUNTING_DB_CONCURRENCY", "4")

# Shared, cross-replica request-per-minute limits for outbound LLM calls. Unset
# or 0 disables that limiter (None); a negative value fails startup. The local
# semaphore above still provides per-process backpressure.
LLM_RATE_LIMIT_RPM_PER_TENANT = _optional_positive_int_env("LLM_RATE_LIMIT_RPM_PER_TENANT")
LLM_RATE_LIMIT_RPM_PER_USER = _optional_positive_int_env("LLM_RATE_LIMIT_RPM_PER_USER")
HEAVY_ROUTE_PRINCIPAL_RPM = _int_env("AGENTFLOW_HEAVY_ROUTE_PRINCIPAL_RPM", 15, ge=1)
# 0 turns the per-tenant heavy-route limit off.
HEAVY_ROUTE_RATE_LIMIT_RPM = _int_env("AGENTFLOW_HEAVY_ROUTE_RPM", 30, ge=0)

# ============ SSE STREAMING ============
# Seconds of producer silence before an SSE stream sends a heartbeat comment.
SSE_HEARTBEAT_INTERVAL_SECONDS = _positive_finite_float_env("SSE_HEARTBEAT_INTERVAL_SECONDS", "15")
# Age after which a distributed SSE slot lease counts as stale: the 30-minute
# SSE connection timeout plus a 5-minute margin.
SSE_CONNECTION_SLOT_TTL_SECONDS = _positive_int_env("SSE_CONNECTION_SLOT_TTL_SECONDS", str(30 * 60 + 5 * 60))
# Deprecated alias: the value of MAX_SSE_CONNECTIONS_PER_REPLICA and MAX_SSE_CONNECTIONS_FLEET when either is unset.
# Honoured for one release; startup logs a warning while it is set.
LEGACY_MAX_SSE_CONNECTIONS = os.getenv("MAX_SSE_CONNECTIONS")
# The deprecated alias as a number: the default for the two caps below.
_LEGACY_SSE_CAP = _int_env("MAX_SSE_CONNECTIONS", 200, ge=0)
# Concurrent SSE streams in one API process (local semaphore; applies with or without Redis). 0 refuses every stream.
MAX_SSE_CONNECTIONS_PER_REPLICA = _int_env("MAX_SSE_CONNECTIONS_PER_REPLICA", _LEGACY_SSE_CAP, ge=0)
# Concurrent SSE streams across every replica (Redis sorted set agentflow:sse:active_connections). 0 refuses every
# stream. Without reachable Redis, production-like environments refuse new streams.
MAX_SSE_CONNECTIONS_FLEET = _int_env("MAX_SSE_CONNECTIONS_FLEET", _LEGACY_SSE_CAP, ge=0)
# Concurrent SSE streams per tenant, fleet-wide (Redis).
MAX_SSE_CONNECTIONS_PER_TENANT = _int_env("MAX_SSE_CONNECTIONS_PER_TENANT", 50, ge=0)
# Concurrent SSE streams per user, fleet-wide (Redis).
MAX_SSE_CONNECTIONS_PER_USER = _int_env("MAX_SSE_CONNECTIONS_PER_USER", 10, ge=0)

# ============ UNATTENDED APPROVALS ============
# An approval requested by an automated (workflow) run waits this long for the
# owner (24 hours by default, A7) before it expires with a recorded timeout
# outcome. Bounded by the shared approval timeout contract (30..86400 seconds).
UNATTENDED_APPROVAL_TIMEOUT_SECONDS = _int_env("AGENTFLOW_UNATTENDED_APPROVAL_TIMEOUT_SECONDS", 86400, ge=30, le=86400)

# ============ PER-TENANT LLM BUDGET ============
LLM_BUDGET_PER_TENANT = _positive_finite_float_env("LLM_BUDGET_PER_TENANT", "100.0")
LLM_BUDGET_PER_USER = _positive_finite_float_env("LLM_BUDGET_PER_USER", str(LLM_BUDGET_PER_TENANT))
LLM_BUDGET_PER_USER_ENABLED_DEFAULT = _env_bool("LLM_BUDGET_PER_USER_ENABLED_DEFAULT", default=True)
# Opt-in deadline for GET /admin/usage/metrics, covering the wait for the
# reporting gate, the pool wait, and the queries. Disabled by default: a slow
# or overlapping report completes. When set, a report still unfinished after
# this many seconds is cancelled and returns 504 with Retry-After.
USAGE_METRICS_DEADLINE_SECONDS = _optional_deadline_seconds_env("USAGE_METRICS_DEADLINE_SECONDS")
# Opt-in for unmanaged pools: overlapping metrics reports for one tenant database
# share one gate of four sessions in this process, so R dashboards take 4
# connections instead of 4R. Disabled by default: each report has its own four
# sessions, so a fast report is not queued behind a slow one. With
# DB_TENANT_REGISTRY_ENABLED the gate is always shared, because bounded
# admission waits would otherwise fail overlapping reports.
USAGE_METRICS_SHARED_GATE = _env_bool("USAGE_METRICS_SHARED_GATE", default=False)
AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS = _positive_int_env(
    "AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS",
    "1000",
)
AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS = _positive_int_env(
    "AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS",
    "64",
)
AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS = _positive_int_env(
    "AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS",
    "500",
)
AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS = _positive_int_env(
    "AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS",
    "1000",
)
# How long a dispatched call whose charge is still unknown keeps its budget
# hold. At expiry its budget charge is estimated at the captured ceiling.
# A late provider receipt replaces the estimate.
AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS = _positive_int_env(
    "AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS",
    "24",
)
# A native provider batch can still be billed until its provider completion
# window closes, so its hold outlives the generic unknown window: it expires
# only after that window (``PROVIDER_BATCH_COMPLETION_WINDOW_HOURS``) plus this
# margin for providers that finish late and for poll/settlement retries.
AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS = _positive_int_env(
    "AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS",
    "48",
)

# Deployment default web search provider (an integration id declaring web_search) for tenants with no selection and
# no web search key of their own; validated when search_web resolves a provider.
WEB_SEARCH_PROVIDER = os.getenv("WEB_SEARCH_PROVIDER", "").strip() or None
# Web app origin for conversation deep links (``<origin>/agent/c/<id>``); None when links are not configured.
WEB_BASE_URL = _validate_web_base_url(os.getenv("AGENTFLOW_WEB_BASE_URL"))

# Background MCP OAuth token refresh worker. Proactively refreshes active,
# refreshable oauth credentials before they expire so the request path rarely
# pays the refresh round trip. Enabled by default; set to false to disable on
# replicas that should not run it.
MCP_TOKEN_REFRESH_WORKER_ENABLED = _env_bool("MCP_TOKEN_REFRESH_WORKER_ENABLED", default=True)
MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS = _positive_int_env("MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS", "120")
# Refresh credentials that expire within this lead time on each scan.
MCP_TOKEN_REFRESH_LEAD_SECONDS = _positive_int_env("MCP_TOKEN_REFRESH_LEAD_SECONDS", "600")

# Per-user MCP tool projections are refreshed independently from OAuth tokens.
# Worker replicas refresh stored snapshots; conversation startup performs no remote I/O.
MCP_TOOL_PROJECTION_TTL_SECONDS = _positive_int_env("MCP_TOOL_PROJECTION_TTL_SECONDS", "900")
# Server freshness hints control refresh scheduling, independently of authorization staleness.
MCP_CATALOG_MAX_CACHE_SECONDS = _positive_int_env("MCP_CATALOG_MAX_CACHE_SECONDS", "3600")
# A stale projection should trigger refresh, not immediately revoke access when
# the provider or refresh worker has a transient outage. Exact grant IDs and
# schema digests remain mandatory throughout this bounded grace period.
MCP_TOOL_PROJECTION_MAX_STALE_SECONDS = _positive_int_env("MCP_TOOL_PROJECTION_MAX_STALE_SECONDS", "86400")
MCP_TOOL_PROJECTION_CONVERSATION_LIMIT = _positive_int_env("MCP_TOOL_PROJECTION_CONVERSATION_LIMIT", "4")
MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED = _env_bool("MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED", default=True)
MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS = _positive_int_env(
    "MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS", "60"
)
MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE = _positive_int_env("MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE", "100")
MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY = _positive_int_env("MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY", "8")

# ============ LLM REQUEST SNAPSHOTS ============
# Durable capture of the assembled request input (system/developer prefix, serialized
# tool schema, message array, and the provider request) for each chat-completion and
# Responses API dispatch, enqueued via the same outbox path as the usage event.
# Capture is independent of a request's ``debug`` flag and covers root and delegated
# calls. Not captured: calls with no tenant, and conversation-bound calls made
# outside a root turn or claimed job (title generation, topic labelling), which
# record only their usage event. Default ON; set to false to disable capture entirely.
LLM_REQUEST_SNAPSHOT_ENABLED = _env_bool("LLM_REQUEST_SNAPSHOT_ENABLED", default=True)

# The llm_request_snapshot_reaper scheduled job deletes snapshot rows older than
# this, then sweeps any blob no longer referenced by a surviving snapshot.
LLM_REQUEST_SNAPSHOT_RETENTION_DAYS = _positive_int_env("LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", "30")

# ============ LLM REQUEST SNAPSHOT MANIFEST WRITES ============
# Captures write per-piece manifests (each message stored once per tenant)
# instead of whole-request blobs. Enable in an environment only once every pod
# there runs a release that reads, applies, composes and reaps manifests. Once
# manifests exist, never deploy a release below that one; turn this off instead,
# which returns new captures to whole-request blobs while every pod keeps
# reading and reaping the manifest rows already written.
LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED = _env_bool("LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED", default=False)

# Cap each scheduled runtime-policy cleanup transaction so retention cannot
# produce an unbounded delete or long-running lock footprint.
RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE = _bounded_positive_int_env(
    "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", "1000", maximum=5000
)
# A run may use several independently committed batches to catch up after an
# outage, but cannot monopolize the worker indefinitely.
RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT = _bounded_positive_int_env(
    "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT", "10000", maximum=50000
)

# ============ OPERATIONAL JOURNAL RETENTION (DATA-7) ============
# The scheduled_job_execution_reaper deletes completed and failed scheduler
# execution rows older than this, keeping each job's latest failure for diagnosis.
SCHEDULED_JOB_EXECUTION_RETENTION_DAYS = _positive_int_env("SCHEDULED_JOB_EXECUTION_RETENTION_DAYS", "7")
# The slack_event_receipt_reaper deletes processed, failed and ignored Slack
# event receipts older than this; Slack stops retrying a delivery within hours.
SLACK_EVENT_RECEIPT_RETENTION_DAYS = _positive_int_env("SLACK_EVENT_RECEIPT_RETENTION_DAYS", "7")
# The client_request_fence_reaper deletes closed client-request admissions and
# then fences with no admission left, once older than this. A client that reuses
# a client_call_id after the window gets a fresh, un-stopped fence.
CLIENT_REQUEST_FENCE_RETENTION_DAYS = _positive_int_env("CLIENT_REQUEST_FENCE_RETENTION_DAYS", "7")

# ============ TEAM WIKI HISTORY ============
# Team (tenant-owned) wiki pages keep this many replace/edit versions per page; personal pages keep 5.
WIKI_TEAM_EDIT_VERSIONS_PER_PAGE = _positive_int_env("WIKI_TEAM_EDIT_VERSIONS_PER_PAGE", "50")
# Days team wiki history and trash entries stay restorable before the wiki_page_version_reaper purges them; personal
# entries keep 30 days.
WIKI_TEAM_VERSION_RETENTION_DAYS = _positive_int_env("WIKI_TEAM_VERSION_RETENTION_DAYS", "365")

# ============ TRACE PHASES ============
# Waterfall/debug rows are profiling data, not conversation history.
# Datadog carries long-tail operational observability; this sidecar keeps
# short-term UI debugging data on its own retention clock.
AGENT_LAB_TRACE_PHASE_RETENTION_DAYS = _positive_int_env("AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", "21")

# ============ KNOWLEDGE BASE / RAG DEFAULTS ============
DEFAULT_EMBEDDING_MODEL = "openai/text-embedding-3-small"


# Operational containment for both memory and Wiki maintenance. This does not
# disable interactive memory reads/writes or provider accounting settlement.
AGENTFLOW_SLEEP_TIME_ENABLED = _env_bool("AGENTFLOW_SLEEP_TIME_ENABLED", default=False)
# Resume newly active conversations separately from the historical recovery scan.
AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED = _env_bool("AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", default=False)
# Evidence-based reconciliation of interrupted maintenance claims. It makes no
# provider call and can never complete an interval whose call is not shown to
# have settled, so it is independent of the two spend switches above; it still
# fails closed so a rollout can enable claim repair deliberately.
AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED = _env_bool("AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED", default=False)
DEFAULT_CHUNK_CONTEXT_MODEL = None
REDIS_URL: str | None = os.getenv("REDIS_URL")
# Optional per-process PostgreSQL connection ceiling. When set, startup fails if
# the worst case computed from DB_POOL_SIZE, DB_MAX_OVERFLOW,
# MAX_TENANT_DATABASE_INSTANCES, DB_PROCESS_ADMISSION_LIMIT and
# DB_TENANT_REGISTRY_ENABLED (framework/database/connection_budget.py) exceeds
# it. Unset: the worst case is only logged.
DB_MAX_CONNECTIONS_PER_PROCESS: int | None = (
    _positive_int_env("DB_MAX_CONNECTIONS_PER_PROCESS", "1") if os.getenv("DB_MAX_CONNECTIONS_PER_PROCESS") else None
)
# The shared Redis client (framework/utils/redis_pool.py) keeps at most this
# many connections per process. A caller that finds them all busy waits up to
# REDIS_POOL_TIMEOUT_MS for one, then fails with a Redis ConnectionError.
REDIS_MAX_CONNECTIONS = _positive_int_env("REDIS_MAX_CONNECTIONS", "256")
# How long, in milliseconds, a caller waits for a free connection from a full
# Redis pool before failing with a Redis ConnectionError.
REDIS_POOL_TIMEOUT_MS = _positive_int_env("REDIS_POOL_TIMEOUT_MS", "2000")
# A Redis command that gets no reply within this many milliseconds fails with a
# Redis TimeoutError instead of hanging its request.
REDIS_SOCKET_TIMEOUT_MS = _positive_int_env("REDIS_SOCKET_TIMEOUT_MS", "5000")
# Opening a new Redis connection fails after this many milliseconds instead of
# waiting on an unreachable server.
REDIS_SOCKET_CONNECT_TIMEOUT_MS = _positive_int_env("REDIS_SOCKET_CONNECT_TIMEOUT_MS", "2000")
# An idle pooled connection is PINGed before reuse once it has been idle this
# many seconds, so a connection the server or a load balancer dropped is
# replaced instead of failing the next command.
REDIS_HEALTH_CHECK_INTERVAL_SECONDS = _positive_int_env("REDIS_HEALTH_CHECK_INTERVAL_SECONDS", "30")
# Separate per-process pool for commands that wait server-side (BLPOP, XREAD
# BLOCK, pub/sub waits). Each waiting stream or tool call holds one connection
# for the whole wait; its read timeout is the longest allowed wait plus
# REDIS_SOCKET_TIMEOUT_MS.
REDIS_BLOCKING_MAX_CONNECTIONS = _positive_int_env("REDIS_BLOCKING_MAX_CONNECTIONS", "512")

# ============ CONVERSATION HISTORY MANAGEMENT ============
# Compaction threshold as a percentage of the model's context window. Before
# every model request the exact outbound payload (system prompt, history and
# tool schemas) plus the reserved output is measured against this share of the
# window; over it, everything before the current user turn is folded into one
# handoff summary.
HISTORY_COMPACTION_THRESHOLD_PCT = _float_env("HISTORY_COMPACTION_THRESHOLD_PCT", 90.0, gt=0.0, le=100.0)

# Default number of recent user messages a compaction carries forward verbatim
# beside the handoff summary (the agent's ``keep_messages`` overrides it).
HISTORY_KEEP_MESSAGES = _int_env("HISTORY_KEEP_MESSAGES", 5, ge=0)

# Token budget for those verbatim user messages, newest first.
HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS = _int_env("HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS", 20000, ge=0)

# Summary generation budget. ``SUMMARY_MAX_TOKENS`` caps the summarizer's
# output; ``SUMMARY_TIMEOUT_SECONDS`` is the hard timeout per summary call.
HISTORY_SUMMARY_MAX_TOKENS = _int_env("HISTORY_SUMMARY_MAX_TOKENS", 10000, ge=1)
HISTORY_SUMMARY_TIMEOUT_SECONDS = _float_env("HISTORY_SUMMARY_TIMEOUT_SECONDS", 30.0, gt=0.0)

# ============ RETRIEVAL DEFAULTS ============
DEFAULT_RETRIEVAL_TOP_K = 10
DEFAULT_RETRIEVAL_SEARCH_TYPE = "hybrid"

# ============ RECOMMENDER DEFAULTS ============
DEFAULT_RECOMMENDER_SYSTEM_PROMPT = (
    "You are an impartial evaluator. Select the candidate that best satisfies the user's request. "
    "Use your judgment from the provided comparison context and prioritize substantive answer quality. "
    'Output strictly in JSON with the following schema: {"index": number, "reason": string}. '
    "The index must be the zero-based index of the best candidate."
)

AUTH_CLAIM_NAMES = resolve_claim_names(
    {
        # Namespace prefix of AgentFlow's custom JWT claims, such as {namespace}tenant: an http(s) URL, normalized to
        # end in "/". Unset uses https://useagentflow.co/.
        "AGENTFLOW_AUTH_CLAIM_NAMESPACE": os.getenv("AGENTFLOW_AUTH_CLAIM_NAMESPACE"),
        # Deprecated name of AGENTFLOW_AUTH_CLAIM_NAMESPACE (any non-empty prefix); setting both fails startup.
        "AUTH0_CLAIM_NAMESPACE": os.getenv("AUTH0_CLAIM_NAMESPACE"),
        # Key of the object claim holding AgentFlow's custom claims, such as {"agentflow": {"tenant": ...}}. Unset
        # uses agentflow.
        "AGENTFLOW_AUTH_CLAIM_KEY": os.getenv("AGENTFLOW_AUTH_CLAIM_KEY"),
        # Deprecated name of AGENTFLOW_AUTH_CLAIM_KEY; setting both fails startup.
        "AUTH0_CLAIM_KEY": os.getenv("AUTH0_CLAIM_KEY"),
        # Second claim-object key, read only for claims the AGENTFLOW_AUTH_CLAIM_KEY object lacks; unset reads none.
        "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY": os.getenv("AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY"),
        # Deprecated name of AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY; setting both fails startup.
        "AUTH0_LEGACY_CLAIM_KEY": os.getenv("AUTH0_LEGACY_CLAIM_KEY"),
        # Extra claim namespaces (comma-separated http(s) URLs, each ending in "/"), read only for claims the primary
        # namespace lacks; unset reads none.
        "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES": os.getenv("AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES"),
        # Deprecated name of AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES; setting both fails startup.
        "AUTH0_LEGACY_CLAIM_NAMESPACES": os.getenv("AUTH0_LEGACY_CLAIM_NAMESPACES"),
    }
)
AUTH_CLAIM_NAMESPACE = AUTH_CLAIM_NAMES.namespace
AUTH_CLAIM_KEY = AUTH_CLAIM_NAMES.key
AUTH_FALLBACK_CLAIM_KEY = AUTH_CLAIM_NAMES.fallback_key
AUTH_FALLBACK_CLAIM_NAMESPACES = AUTH_CLAIM_NAMES.fallback_namespaces
# Deprecated aliases of the claim names above, kept for extensions until ES-1136.
AUTH0_CLAIM_NAMESPACE = AUTH_CLAIM_NAMESPACE
AUTH0_CLAIM_KEY = AUTH_CLAIM_KEY
AUTH0_LEGACY_CLAIM_KEY = AUTH_FALLBACK_CLAIM_KEY
AUTH0_LEGACY_CLAIM_NAMESPACES = AUTH_FALLBACK_CLAIM_NAMESPACES


# ============ CONTENT PACKS ============
# Base content defines this installation's default agent behavior and loads
# before framework-shipped generic content. Loaded extension descriptors own
# additive content roots that load after the effective base.
def _env_path_list(name: str) -> list[str]:
    return [p.strip() for p in os.getenv(name, "").split(",") if p.strip()]


def _env_identifier_list(name: str) -> tuple[str, ...]:
    """A comma-separated list of distinct lowercase identifiers; unset or blank is the empty list."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return ()
    values = tuple(item.strip() for item in raw.split(","))
    for index, value in enumerate(values):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", value):
            raise ValueError(f"{name}[{index}] is not a lowercase identifier: {name} is a comma-separated list of them")
    if len(set(values)) != len(values):
        raise ValueError(f"{name} lists a value twice")
    return values


def _runtime_scope_partitioning_activation() -> bool:
    enabled = _env_bool("RUNTIME_SCOPE_PARTITIONING_ENABLED", default=False)
    drain_confirmed = _env_bool("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", default=False)
    if enabled and not drain_confirmed:
        raise ValueError(
            "RUNTIME_SCOPE_PARTITIONING_ENABLED requires "
            "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED=true after the claim-aware rollout is drained"
        )
    return enabled


AGENTFLOW_BASE_CONTENT_PATHS: list[str] = _env_path_list("AGENTFLOW_BASE_CONTENT_PATHS")
AGENTFLOW_EXTENSION_MODULES: list[str] = _env_path_list("AGENTFLOW_EXTENSION_MODULES")


def _content_packages(raw: str) -> list[str]:
    names = (runtime_name(module.strip()) for module in raw.split(",") if module.strip())
    return list(dict.fromkeys(names))


# The default installation composes bundled agents; an explicit empty value is extension-only.
AGENTFLOW_AGENT_PACKAGES = _content_packages(os.getenv("AGENTFLOW_AGENT_PACKAGES", "agentflow_core.bundled.agents"))
AGENTFLOW_TOOL_PACKAGES = _content_packages(os.getenv("AGENTFLOW_TOOL_PACKAGES", "agentflow_core.bundled.tools"))
AGENTFLOW_DEFAULT_CONTENT_ENABLED = _env_bool("AGENTFLOW_DEFAULT_CONTENT_ENABLED", default=True)
DEFAULT_FIRST_PARTY_MODULES = ("agentflow_core.first_party.brand", "agentflow_core.first_party.model_council")


def _validated_first_party(modules: tuple[str, ...]) -> tuple[str, ...]:
    if not all(isinstance(module, str) for module in modules):
        raise ValueError("AGENTFLOW_FIRST_PARTY_MODULES must list distinct exact supported first-party module paths")
    names = tuple(runtime_name(module) for module in modules)
    if len(set(names)) != len(names) or any(name not in DEFAULT_FIRST_PARTY_MODULES for name in names):
        raise ValueError("AGENTFLOW_FIRST_PARTY_MODULES must list distinct exact supported first-party module paths")
    return names


def _first_party_modules_env() -> tuple[str, ...]:
    raw = os.getenv("AGENTFLOW_FIRST_PARTY_MODULES")
    if raw is None:
        return DEFAULT_FIRST_PARTY_MODULES if AGENTFLOW_DEFAULT_CONTENT_ENABLED else ()
    modules = tuple(raw.split(",")) if raw else ()
    return _validated_first_party(modules)


AGENTFLOW_FIRST_PARTY_MODULES = _first_party_modules_env()
# Activate only after all approval API readers and workers support durable dispatch waits.
AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED = _env_bool(
    "AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED", default=False
)
AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED = _env_bool(
    "AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED", default=False
)

# Capture new approval phases and fully joined ordinary roots; historical work remains outcome-unknown.
AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED = _env_bool("AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED", default=False)
# Older reconcilers treat a completed predecessor as failure of the still-waiting run.
# Enable only after all readers/workers support linked successor checkpoints.
AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED = _env_bool(
    "AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED", default=False
)
if AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED and not (
    AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED and AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED
):
    raise ValueError("Foreground approval successors require durable foreground approvals and step recovery")

AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED = _env_bool("AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", default=True)
# Health/docs-only mode: start the API with no database configuration; readiness stays unhealthy.
AGENTFLOW_ALLOW_NO_DATABASE = _env_bool("AGENTFLOW_ALLOW_NO_DATABASE", default=False)
AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED = _env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True)
# Provider id that selects the built-in provider (no external behaviour) for every plugin kind.
DEFAULT_PROVIDER_ID = "default"
AGENTFLOW_ADMIN_AUTH_PROVIDER = os.getenv("AGENTFLOW_ADMIN_AUTH_PROVIDER", "default").strip() or "default"
# Extension provider that verifies direct machine tokens; "default" keeps the built-in M2M trust lists.
AGENTFLOW_MACHINE_AUTH_PROVIDER = os.getenv("AGENTFLOW_MACHINE_AUTH_PROVIDER", "default").strip() or "default"
AGENTFLOW_LEGACY_M2M_AUTH_ENABLED = _env_bool("AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", default=True)
AGENTFLOW_RUNTIME_AUTH_PROVIDER = os.getenv("AGENTFLOW_RUNTIME_AUTH_PROVIDER", "default").strip() or "default"
AGENTFLOW_SCOPE_DIRECTORY_PROVIDER = os.getenv("AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "default").strip() or "default"
AGENTFLOW_SCOPE_RESOLVER_PROVIDER = os.getenv("AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "default").strip() or "default"
AGENTFLOW_TENANT_MAPPING_PROVIDER = os.getenv("AGENTFLOW_TENANT_MAPPING_PROVIDER", "default").strip() or "default"
# This is an issuer switch, not a replica-local read switch. It is copied into
# each signed runtime session so every processing replica makes the same decision.
# Cutover is deliberately two-phase: first deploy claim-aware code everywhere
# with both flags false; then drain old tasks and the maximum one-hour session
# TTL before starting enabled issuers. Startup fails closed unless the deployment
# explicitly confirms that drain invariant.
RUNTIME_SCOPE_PARTITIONING_ENABLED = _runtime_scope_partitioning_activation()
AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED = _env_bool(
    "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED",
    default=True,
)
AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED = _env_bool(
    "AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED",
    default=False,
)
# Run-completion callbacks are delivered over https because the body carries
# conversation and run identifiers. Local development frequently has no TLS
# terminator in front of the receiver, so plaintext http is available behind an
# explicit flag rather than by inferring intent from ENVIRONMENT — a deployment
# that accidentally looks like development must not silently downgrade a
# customer's callback to cleartext.
AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL = _env_bool("AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL", default=False)
# Bundled connection providers (``connection_providers/<id>/``) this deployment offers, as a comma-separated
# list of provider ids, for example "google_drive,github,notion". Unset or empty offers none. Each enabled
# provider requires its platform OAuth client settings (and any public settings its manifest declares), named in
# its manifest, for example CONNECTIONS_GITHUB_CLIENT_ID / CONNECTIONS_GITHUB_CLIENT_SECRET; startup fails when
# one is missing.
AGENTFLOW_CONNECTION_PROVIDERS: tuple[str, ...] = _env_identifier_list("AGENTFLOW_CONNECTION_PROVIDERS")
# Development-only deterministic sales dataset tools for data-bound view verification.
AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED = _env_bool("AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED", default=False)
AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS = _positive_int_env("AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS", "1800")


# ============ SETTINGS ============
DEFAULT_MAX_REQUEST_BODY_BYTES = 104 * 1024 * 1024


class Settings(AuthSettings):
    """Environment-based settings that can override defaults."""

    # Startup prints a validation error, and the rejected input can hold a secret: a field's own value, or the whole
    # settings dict when a model-level validator raises. A validator's own message must not repeat the value either.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    REDIS_URL: str | None = Field(
        default=REDIS_URL, description="Redis connection URL for shared coordination and event delivery."
    )
    REDIS_MAX_CONNECTIONS: int = Field(
        default=REDIS_MAX_CONNECTIONS, gt=0, description="Maximum connections in the shared Redis command pool."
    )
    REDIS_BLOCKING_MAX_CONNECTIONS: int = Field(
        default=REDIS_BLOCKING_MAX_CONNECTIONS,
        gt=0,
        description="Maximum connections reserved for blocking Redis commands.",
    )
    REDIS_POOL_TIMEOUT_MS: int = Field(
        default=REDIS_POOL_TIMEOUT_MS, gt=0, description="Maximum milliseconds waiting for a shared Redis connection."
    )
    REDIS_SOCKET_TIMEOUT_MS: int = Field(
        default=REDIS_SOCKET_TIMEOUT_MS, gt=0, description="Maximum milliseconds waiting for a Redis command response."
    )
    REDIS_SOCKET_CONNECT_TIMEOUT_MS: int = Field(
        default=REDIS_SOCKET_CONNECT_TIMEOUT_MS,
        gt=0,
        description="Maximum milliseconds establishing a Redis connection.",
    )
    REDIS_HEALTH_CHECK_INTERVAL_SECONDS: int = Field(
        default=REDIS_HEALTH_CHECK_INTERVAL_SECONDS, gt=0, description="Seconds between Redis connection health checks."
    )
    AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS: int = Field(
        default=AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
        gt=0,
        description="Maximum connections for the budget authority Redis pool.",
    )
    AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS: int = Field(
        default=AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS,
        gt=0,
        description="Hours before an uncertain provider charge is estimated at its reserved ceiling.",
    )
    AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS: int = Field(
        default=AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS,
        gt=0,
        description="Additional hours to retain provider batch holds after their completion window.",
    )
    TOOL_ROOT_CONCURRENCY_LIMIT: int = Field(
        default=TOOL_ROOT_CONCURRENCY_LIMIT,
        gt=0,
        description="Maximum concurrent tool operations across branches of one root call.",
    )
    TOOL_TENANT_CONCURRENCY_LIMIT: int = Field(
        default=TOOL_TENANT_CONCURRENCY_LIMIT,
        gt=0,
        description="Maximum concurrent tool operations across roots in one tenant.",
    )
    TOOL_CONCURRENCY_WAIT_SECONDS: int = Field(
        default=TOOL_CONCURRENCY_WAIT_SECONDS, gt=0, description="Maximum seconds waiting for shared tool capacity."
    )
    GOAL_BACKGROUND_JOB_MAX_ATTEMPTS: int = Field(
        default=GOAL_BACKGROUND_JOB_MAX_ATTEMPTS, gt=0, description="Maximum attempts for a goal background job."
    )
    GOAL_MAX_BACKGROUND_TURNS_PER_DAY: int = Field(
        default=GOAL_MAX_BACKGROUND_TURNS_PER_DAY, gt=0, description="Maximum unattended goal turns per day."
    )
    GOAL_MAX_BACKGROUND_TURNS_TOTAL: int = Field(
        default=GOAL_MAX_BACKGROUND_TURNS_TOTAL, gt=0, description="Maximum unattended turns over a goal lifetime."
    )
    MAX_SSE_CONNECTIONS_FLEET: int = Field(
        default=MAX_SSE_CONNECTIONS_FLEET,
        ge=0,
        description="Maximum concurrent SSE connections across replicas; zero refuses all streams.",
    )
    MAX_SSE_CONNECTIONS_PER_REPLICA: int = Field(
        default=MAX_SSE_CONNECTIONS_PER_REPLICA,
        ge=0,
        description="Maximum concurrent SSE connections in a replica; zero refuses all streams.",
    )
    MAX_SSE_CONNECTIONS_PER_TENANT: int = Field(
        default=MAX_SSE_CONNECTIONS_PER_TENANT, ge=0, description="Maximum concurrent SSE connections for one tenant."
    )
    MAX_SSE_CONNECTIONS_PER_USER: int = Field(
        default=MAX_SSE_CONNECTIONS_PER_USER, ge=0, description="Maximum concurrent SSE connections for one user."
    )
    SSE_CONNECTION_SLOT_TTL_SECONDS: int = Field(
        default=SSE_CONNECTION_SLOT_TTL_SECONDS,
        gt=0,
        description="Seconds before a distributed SSE connection slot expires.",
    )
    SSE_HEARTBEAT_INTERVAL_SECONDS: float = Field(
        default=SSE_HEARTBEAT_INTERVAL_SECONDS,
        gt=0,
        allow_inf_nan=False,
        description="Seconds of producer silence before an SSE heartbeat.",
    )
    UNATTENDED_APPROVAL_TIMEOUT_SECONDS: int = Field(
        default=UNATTENDED_APPROVAL_TIMEOUT_SECONDS,
        validation_alias="AGENTFLOW_UNATTENDED_APPROVAL_TIMEOUT_SECONDS",
        ge=30,
        le=86400,
        description="Seconds an automated run waits for owner approval before expiring.",
    )
    WEB_BASE_URL: str | None = Field(
        default=WEB_BASE_URL,
        validation_alias="AGENTFLOW_WEB_BASE_URL",
        description="External web app origin; one tenant hostname label may use the {tenant} placeholder.",
    )
    AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL: StrictEnvBool = Field(
        default=AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL,
        description="Permit HTTP completion callbacks in addition to HTTPS.",
    )
    AGENTFLOW_SLEEP_TIME_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_SLEEP_TIME_ENABLED, description="Enable sleep-time memory maintenance."
    )
    AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED,
        description="Enable recovery of interrupted sleep-time maintenance.",
    )
    AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED, description="Enable scheduled sleep-time reconciliation."
    )
    AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED,
        description="Use durable approval waits for background runs.",
    )
    LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED: StrictEnvBool = Field(
        default=LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED,
        description="Write LLM request snapshots as per-piece manifests instead of whole-request blobs.",
    )
    AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED,
        description="Use durable approval waits for foreground runs.",
    )
    AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED,
        description="Enable foreground step recovery after interrupted execution.",
    )
    AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_FOREGROUND_APPROVAL_SUCCESSORS_ENABLED,
        description="Enable successor turns for durable foreground approvals.",
    )
    AGENTFLOW_LEGACY_M2M_AUTH_ENABLED: StrictEnvBool = Field(
        default=AGENTFLOW_LEGACY_M2M_AUTH_ENABLED,
        description="Enable the configured legacy machine-to-machine authentication provider.",
    )
    AGENTFLOW_ADMIN_AUTH_PROVIDER: str = Field(
        default=AGENTFLOW_ADMIN_AUTH_PROVIDER,
        description="Extension provider for administrator authentication; default selects the builtin provider.",
    )
    AGENTFLOW_MACHINE_AUTH_PROVIDER: str = Field(
        default=AGENTFLOW_MACHINE_AUTH_PROVIDER,
        description=(
            "Extension provider for direct machine tokens (docs/admin-auth-providers.md); default selects the built-in "
            "trusted M2M issuers, and any other provider cannot be combined with them."
        ),
    )
    AGENTFLOW_RUNTIME_AUTH_PROVIDER: str = Field(
        default=AGENTFLOW_RUNTIME_AUTH_PROVIDER,
        description="Extension provider for runtime authentication; default selects the builtin provider.",
    )
    AGENTFLOW_SCOPE_DIRECTORY_PROVIDER: str = Field(
        default=AGENTFLOW_SCOPE_DIRECTORY_PROVIDER, description="Extension provider for the runtime scope directory."
    )
    AGENTFLOW_SCOPE_RESOLVER_PROVIDER: str = Field(
        default=AGENTFLOW_SCOPE_RESOLVER_PROVIDER,
        description="Extension provider for resolving selected runtime scopes.",
    )
    AGENTFLOW_TENANT_MAPPING_PROVIDER: str = Field(
        default=AGENTFLOW_TENANT_MAPPING_PROVIDER, description="Extension provider for mapping principals to tenants."
    )
    AGENTFLOW_EXTENSION_MODULES: Annotated[list[str], NoDecode] = Field(
        default=AGENTFLOW_EXTENSION_MODULES,
        description="Comma-separated extension module paths loaded by this installation.",
    )
    AGENTFLOW_FIRST_PARTY_MODULES: Annotated[tuple[str, ...], NoDecode] = Field(
        default=AGENTFLOW_FIRST_PARTY_MODULES,
        description="Distinct exact module paths selecting bundled first-party contributions.",
    )
    AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(),
        description=(
            "Comma-separated exact tenant names whose users may only chat unless they are tenant admins "
            "(docs/chat-only-members.md); set it on API and worker processes. Empty restricts no tenant."
        ),
    )
    AGENTFLOW_CHAT_ONLY_MAX_UPLOAD_BYTES: int = Field(
        default=10 * 1024 * 1024, ge=1, description="Largest attachment, in bytes, a chat-only member may upload."
    )
    AGENTFLOW_CHAT_ONLY_MAX_UPLOADS: int = Field(
        default=200, ge=0, description="Attachments a chat-only member may have stored at one time."
    )
    RUNTIME_SCOPE_PARTITIONING_ENABLED: StrictEnvBool = Field(
        default=RUNTIME_SCOPE_PARTITIONING_ENABLED,
        description="Enable runtime scope partitioning after the claim-aware rollout is drained.",
    )
    RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED: StrictEnvBool = Field(
        default=False, description="Confirm the claim-aware rollout is drained before enabling scope partitioning."
    )

    @field_validator("WEB_BASE_URL")
    @classmethod
    def _web_base_url(cls, value: str | None) -> str | None:
        return _validate_web_base_url(value)

    @field_validator("AGENTFLOW_EXTENSION_MODULES", mode="before")
    @classmethod
    def _extension_modules(cls, value: object) -> object:
        return [part.strip() for part in value.split(",") if part.strip()] if isinstance(value, str) else value

    @field_validator("AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", mode="before")
    @classmethod
    def _chat_only_member_tenants(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        tenants = value.split(",") if value else []
        # A misspelled name would silently leave its tenant unrestricted, so anything inexact stops the process.
        if any(_TENANT_NAME_RE.fullmatch(tenant) is None for tenant in tenants):
            raise ValueError("AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS must be a comma-separated list of exact tenant names")
        if len(set(tenants)) != len(tenants):
            raise ValueError("AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS cannot contain duplicate tenant names")
        return frozenset(tenants)

    @field_validator("AGENTFLOW_FIRST_PARTY_MODULES", mode="before")
    @classmethod
    def _first_party_modules(cls, value: object) -> object:
        modules = (tuple(value.split(",")) if value else ()) if isinstance(value, str) else value
        if not isinstance(modules, tuple):
            raise ValueError("AGENTFLOW_FIRST_PARTY_MODULES must be a tuple or comma-separated module paths")
        return _validated_first_party(modules)

    @field_validator(
        "AGENTFLOW_ADMIN_AUTH_PROVIDER",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER",
        "AGENTFLOW_RUNTIME_AUTH_PROVIDER",
        "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER",
        "AGENTFLOW_SCOPE_RESOLVER_PROVIDER",
        "AGENTFLOW_TENANT_MAPPING_PROVIDER",
    )
    @classmethod
    def _provider_name(cls, value: str) -> str:
        return value.strip() or "default"

    @model_validator(mode="after")
    def _partitioning_activation(self) -> "Settings":
        if self.RUNTIME_SCOPE_PARTITIONING_ENABLED and not self.RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED:
            raise ValueError(
                "RUNTIME_SCOPE_PARTITIONING_ENABLED requires "
                "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED=true after the claim-aware rollout is drained"
            )
        return self

    CUSTOMER_TOOLKITS_ENABLED: StrictEnvBool = Field(
        default=True,
        description=(
            "Expose the tenant-managed customer toolkit import, list and validate endpoints in this deployment."
        ),
    )
    CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER: StrictEnvBool | None = Field(
        default=None,
        description=(
            "Require SugarBun sandbox readiness before customer toolkits run; None requires it whenever ENVIRONMENT "
            "is not a development environment."
        ),
    )
    SEMAPHORE_LIMIT: int = Field(
        default=10,
        gt=0,
        description=(
            "Default concurrency bound for bounded_gather fan-out (agentflow_core.utils.async_tasks) when the caller "
            "passes no explicit limit."
        ),
    )
    AGENTFLOW_TOOL_EVENT_MAX_CHARS: int = Field(
        default=262144,
        gt=0,
        description=(
            "Maximum characters of tool result content in client-facing tool events; the full result is kept for model "
            "history and persistence."
        ),
    )
    QUESTION_TIMEOUT_SECONDS: int | None = Field(
        default=None,
        gt=0,
        description="Seconds an agent question waits for an answer before timing out; None waits indefinitely.",
    )
    QUESTION_REDIS_POLL_INTERVAL_SECONDS: float = Field(
        default=0.5,
        gt=0,
        allow_inf_nan=False,
        description="Seconds between Redis polls while waiting for a question answer coordinated across workers.",
    )
    LOG_LEVEL: Literal["CRITICAL", "FATAL", "ERROR", "WARN", "WARNING", "INFO", "DEBUG", "NOTSET"] = Field(
        default="INFO", description="Application log verbosity (level name, case-insensitive), applied at API startup."
    )
    CORS_ALLOWED_ORIGINS: str = Field(
        default="",
        description=(
            "Comma-separated exact origins allowed for cross-origin browser requests, in addition to "
            "CORS_ALLOWED_ORIGIN_REGEX."
        ),
    )
    CORS_ALLOWED_ORIGIN_REGEX: str | None = Field(
        default=None,
        description=(
            "Regex of allowed CORS origins; None allows localhost/127.0.0.1 on any port when LOCAL_DEVELOPMENT is on, "
            "and no regex otherwise."
        ),
    )
    WORKER_CONCURRENCY: int = Field(
        default=5, gt=0, description="Maximum tenants each background worker loop polls concurrently."
    )
    WORKER_MODE: Literal["web", "worker", "both"] | None = Field(
        default=None,
        description=(
            "Process role: web (HTTP only), worker (background loops) or both; None means both in local development "
            "and fails startup elsewhere."
        ),
    )
    UVICORN_WORKERS: int | None = Field(
        default=None,
        gt=0,
        description=(
            "HTTP worker count hint for cross-worker approval and question coordination; first set of UVICORN_WORKERS, "
            "WEB_CONCURRENCY, GUNICORN_WORKERS wins."
        ),
    )
    WEB_CONCURRENCY: int | None = Field(
        default=None,
        gt=0,
        description=(
            "HTTP worker count hint used when UVICORN_WORKERS is unset; with none of the three hints set the count is "
            "1."
        ),
    )
    GUNICORN_WORKERS: int | None = Field(
        default=None,
        gt=0,
        description=(
            "HTTP worker count hint used when UVICORN_WORKERS and WEB_CONCURRENCY are unset; with none set the count "
            "is 1."
        ),
    )
    BATCH_WORKER_MAX_BACKGROUND_TASKS: int = Field(
        default=20,
        gt=0,
        description="Process-wide limit on long-lived batch job tasks one worker process runs concurrently.",
    )
    BATCH_WORKER_MAX_BACKGROUND_TASKS_PER_TENANT: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Per-tenant limit on concurrent long-lived batch job tasks in one worker process; None inherits "
            "BATCH_WORKER_MAX_BACKGROUND_TASKS."
        ),
    )
    BATCH_WORKER_POLL_INTERVAL_SECONDS: float = Field(
        default=2.0,
        ge=0.1,
        allow_inf_nan=False,
        description="Seconds between batch worker polls for queued background jobs (at least 0.1).",
    )
    INTERIM_WAKE_CONCURRENCY: int = Field(
        default=8,
        gt=0,
        description=(
            "Per-process limit on concurrently executing agent-message wakes, taken after the durable wake is admitted."
        ),
    )
    CONVERSATION_WAKE_BUDGET: int = Field(
        default=60,
        gt=0,
        description=(
            "Maximum agent-message wakes per conversation and wake chain in one burst; a burst resets after 16 idle "
            "minutes."
        ),
    )
    AGENTFLOW_ENABLE_PUBLIC_DOCS: StrictEnvBool | None = Field(
        default=None,
        description=(
            "Serve public Swagger, ReDoc and OpenAPI docs; None enables them only when ENVIRONMENT is dev, "
            "development, test, testing or local."
        ),
    )
    AGENTFLOW_MAX_REQUEST_BODY_BYTES: int = Field(
        default=DEFAULT_MAX_REQUEST_BODY_BYTES,
        ge=0,
        description=(
            "Maximum accepted HTTP request body size in bytes (default 104 MiB); larger requests get 413, and 0 "
            "disables the limit."
        ),
    )
    AGENTFLOW_CHAT_SERVICE_TIER: Literal["auto", "default", "flex", "priority"] | None = Field(
        default=None,
        description=(
            "Provider service tier for interactive chat LLM calls when the tenant sets none; None leaves the provider "
            "default."
        ),
    )
    AGENTFLOW_BACKGROUND_SERVICE_TIER: Literal["auto", "default", "flex", "priority"] | None = Field(
        default=None,
        description=(
            "Provider service tier for background and capability LLM calls when the tenant sets none; None leaves the "
            "provider default."
        ),
    )
    ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL: Literal["5m", "1h"] | None = Field(
        default=None,
        description=(
            "Anthropic prompt-cache TTL for system prompt and tool-schema breakpoints (5m or 1h); None uses 5m."
        ),
    )
    ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL: Literal["5m", "1h"] | None = Field(
        default=None,
        description="Anthropic prompt-cache TTL for conversation-history breakpoints (5m or 1h); None uses 5m.",
    )
    ANTHROPIC_PRIOR_TURN_CACHE: StrictEnvBool = Field(
        default=True,
        description=(
            "Place a separate Anthropic cache breakpoint on prior conversation history, in addition to the system and "
            "tools breakpoints."
        ),
    )
    ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS: int = Field(
        default=4,
        gt=0,
        description="Minimum completed user turns before the sliding prior-turn Anthropic cache breakpoint is placed.",
    )
    OPENAI_PROMPT_CACHE_RETENTION: Literal["in_memory", "24h"] = Field(
        default="24h",
        description="Prompt-cache retention requested for OpenAI models that support both policies: in_memory or 24h.",
    )
    AGENTFLOW_PYODIDE_DIR: str | None = Field(
        default=None,
        description="Directory holding the pinned Pyodide sandbox assets; None uses /opt/agentflow/pyodide.",
    )
    SUGARBUN_CLI: str | None = Field(
        default=None,
        description=(
            "Path to the sugarbun CLI the sandbox runs; None uses the CLI bundled with the sugarbun package, else "
            "sugarbun on PATH. The sugarbun binding reads the same variable."
        ),
    )
    AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Path to a JSON file mapping tenants to provider billing accounts for daily provider cost reconciliation; "
            "None configures no scopes."
        ),
    )
    BUCKET_PREFIX: str | None = Field(
        default=None,
        description=(
            "Prefix of tenant S3 bucket names ({BUCKET_PREFIX}-{ENVIRONMENT}-{tenant}-pipeline); None uses agentflow."
        ),
    )
    S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT: StrictEnvBool = Field(
        default=False,
        description=(
            "Local-only opt-in for S3-compatible endpoints lacking bucket public-access and encryption APIs; remote or "
            "unknown endpoints still fail closed."
        ),
    )
    S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS: str = Field(
        default="",
        description=(
            "Comma-separated non-loopback endpoint hosts accepted by S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT; loopback "
            "hosts are always accepted."
        ),
    )
    AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED: StrictEnvBool = Field(
        default=False,
        description=(
            "Queue tenant provisioning requests and run the provisioning worker; enable on API and worker processes "
            "together."
        ),
    )
    APPROVAL_REDIS_POLL_INTERVAL_SECONDS: float = Field(
        default=0.5,
        gt=0,
        allow_inf_nan=False,
        description="Seconds between Redis polls while coordinating tool approvals across workers.",
    )
    DOCUMENT_PARSER_CONCURRENCY: int = Field(
        default=2,
        ge=1,
        le=16,
        description="Native document parser child processes allowed per event loop; size it for total worker memory.",
    )
    DOCUMENT_PARSER_CPU_SECONDS: int = Field(
        default=60, ge=1, le=600, description="CPU-time limit in seconds for each native document parser child process."
    )
    PDF_IMAGE_CAPTURE_TIMEOUT_SECONDS: int = Field(
        default=600,
        ge=1,
        le=900,
        description="CPU and wall-clock budget for whole-PDF image capture before transcription starts.",
    )
    DOCUMENT_PARSER_WALL_SECONDS: int = Field(
        default=120,
        ge=1,
        le=900,
        description=(
            "Wall-clock limit in seconds for each native document parser run; a smaller per-call limit takes "
            "precedence."
        ),
    )
    DOCUMENT_PARSER_MEMORY_MB: int = Field(
        default=1024,
        ge=256,
        le=8192,
        description="Address-space limit in MB for each native document parser child process (enforced on Linux only).",
    )

    # PostgreSQL timeout settings are bounded by a signed 32-bit millisecond value.
    AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS: int = Field(
        default=5,
        ge=1,
        le=2_147_483,
        description=(
            "PostgreSQL lock_timeout in seconds for Alembic migrations; a blocked migration fails and can resume once "
            "the conflict drains."
        ),
    )
    AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS: int = Field(
        default=1800,
        ge=0,
        le=2_147_483,
        description=(
            "PostgreSQL statement_timeout in seconds per migration SQL statement; 0 disables it, for reviewed "
            "maintenance windows only."
        ),
    )

    AWS_REGION: str = Field(
        default="us-east-1", description="AWS region of the Secrets Manager client used for platform secrets."
    )
    AGENTFLOW_SECRET_PREFIX: str = Field(
        default="agentflow",
        description=(
            "Prefix of platform LLM secret names in AWS Secrets Manager: {prefix}/{ENVIRONMENT}/llm/{provider}."
        ),
    )
    BEDROCK_API_KEY_SECRET_ID: str = Field(
        default="",
        description=(
            "Secrets Manager ID of a secret holding a platform Bedrock API key; empty uses AWS credential-chain "
            "authentication with no lookup."
        ),
    )
    SECRETS_CACHE_TTL_SEC: int = Field(
        default=3600,
        ge=0,
        description="Seconds a fetched platform LLM API key stays cached; 0 disables reuse of completed lookups.",
    )
    PLATFORM_LLM_API_KEY_SOURCE: Literal["secrets_manager_then_environment", "secrets_manager", "environment"] = Field(
        default="environment",
        description=(
            "Where platform LLM provider keys come from: environment only (default), Secrets Manager then environment, "
            "or Secrets Manager only. Hosted deployments that keep keys in Secrets Manager set it explicitly."
        ),
    )

    DECISION_INBOX_ENABLED: StrictEnvBool = Field(
        default=False,
        description="Enable the personal decision inbox API and its MCP resource.",
    )

    # Agent-as-MCP-server: each opted-in agent is served at {AGENT_MCP_PUBLIC_BASE_URL}/mcp/x/{public_id}.
    # AgentFlow is the OAuth authorization server for those URLs (issuer = AGENT_MCP_PUBLIC_BASE_URL) and signs
    # its own audience-bound access tokens; the OIDC provider (AGENT_MCP_OIDC_*) is only the upstream user login.
    AGENT_MCP_SERVER_ENABLED: StrictEnvBool = Field(
        default=False,
        description="Serve opted-in agents as MCP servers, with AgentFlow as their OAuth authorization server.",
    )
    AGENT_MCP_PUBLIC_BASE_URL: str | None = Field(
        default=None,
        description=(
            "Public origin of agent MCP servers and their OAuth issuer (no trailing slash); also the fallback base for "
            "the MCP OAuth callback."
        ),
    )
    # HMAC key (>= 32 bytes) for MCP access tokens and signed OAuth transaction state. Rotate to revoke everything.
    AGENT_MCP_TOKEN_SECRET: SecretStr | None = Field(
        default=None,
        description=(
            "HMAC key (at least 32 bytes) signing agent MCP access tokens and OAuth state; rotating it revokes every "
            "token."
        ),
    )
    # Upstream login: a confidential web client whose access tokens the built-in user verifier accepts.
    # app/mcp_server/oauth/config.py validates these when the server is enabled.
    AGENT_MCP_OIDC_ISSUER: str | None = Field(
        default=None,
        description=(
            "Issuer URL of the OpenID Connect provider that signs agent MCP users in, exactly as its discovery "
            "document states it; must also be a trusted user issuer."
        ),
    )
    AGENT_MCP_OIDC_CLIENT_ID: str | None = Field(
        default=None, description="Client ID of the confidential web client used for agent MCP user login."
    )
    AGENT_MCP_OIDC_CLIENT_SECRET: SecretStr | None = Field(
        default=None, description="Client secret of the confidential web client used for agent MCP user login."
    )
    AGENT_MCP_OIDC_AUDIENCE: str | None = Field(
        default=None,
        description="Value of the audience parameter in the authorization request; None sends no audience.",
    )
    AGENT_MCP_OIDC_SCOPES: str = Field(
        default="openid profile email offline_access",
        description=(
            "Space-separated scopes requested at agent MCP user login; must include openid and whatever the provider "
            "requires to issue a refresh token."
        ),
    )
    AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT: str | None = Field(
        default=None,
        description=(
            "Authorization endpoint of the agent MCP login provider; set together with AGENT_MCP_OIDC_TOKEN_ENDPOINT, "
            "or leave both unset to use OIDC discovery."
        ),
    )
    AGENT_MCP_OIDC_TOKEN_ENDPOINT: str | None = Field(
        default=None,
        description=(
            "Token endpoint of the agent MCP login provider, which receives the client secret and refresh tokens; set "
            "together with AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT."
        ),
    )
    AGENT_MCP_AUTH0_ISSUER: str | None = Field(
        default=None,
        description="Deprecated by AGENT_MCP_OIDC_ISSUER: issuer of the Auth0 web client for agent MCP user login.",
    )
    AGENT_MCP_AUTH0_CLIENT_ID: str | None = Field(
        default=None,
        description=(
            "Deprecated by AGENT_MCP_OIDC_CLIENT_ID: client ID of the Auth0 web client used for agent MCP user login."
        ),
    )
    AGENT_MCP_AUTH0_CLIENT_SECRET: SecretStr | None = Field(
        default=None,
        description=(
            "Deprecated by AGENT_MCP_OIDC_CLIENT_SECRET: client secret of the Auth0 web client used for agent MCP user "
            "login."
        ),
    )
    AGENT_MCP_AUTH0_AUDIENCE: str | None = Field(
        default=None,
        description="Deprecated by AGENT_MCP_OIDC_AUDIENCE: audience requested from Auth0 for agent MCP user login.",
    )
    # Exact non-loopback redirect URIs public MCP clients may use. Loopback (http://localhost|127.0.0.1, any port)
    # is always allowed for native clients such as Claude Code.
    AGENT_MCP_ALLOWED_REDIRECT_URIS: str = Field(
        default="https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback",
        description=(
            "Comma-separated exact https redirect URIs public MCP clients may use; loopback redirects are always "
            "allowed."
        ),
    )
    AGENT_MCP_ALLOWED_ORIGINS: str = Field(
        default="",
        description=(
            "Comma-separated browser Origins allowed to call agent MCP endpoints; requests without an Origin header "
            "are not checked."
        ),
    )
    AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS: int = Field(
        default=900, description="Lifetime in seconds of agent MCP OAuth access tokens; must be positive."
    )
    AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS: int = Field(
        default=30 * 24 * 3600,
        description="Lifetime in seconds of agent MCP OAuth refresh tokens (default 30 days); must be positive.",
    )
    ENCRYPTION_KEY: SecretStr | None = Field(
        default=None,
        description=(
            "Platform master key (64 hex characters, 32 bytes) for tenant secrets saved through the API; validated at "
            "startup when set and required in production-like environments. Code reads it through "
            "agentflow_core.config.master_key.master_key_bytes()."
        ),
    )
    AGENTFLOW_RUNTIME_SESSION_SECRET: SecretStr | None = Field(
        default=None,
        description=(
            "Signing secret for runtime session tokens; when unset, local development uses a fixed key and other "
            "environments refuse them."
        ),
    )
    AGENTFLOW_RUNTIME_SESSION_ISSUER: str | None = Field(
        default=None,
        description=(
            "Issuer stamped on new runtime session tokens; the built-in agentflow-runtime issuer stays accepted. None "
            "uses agentflow-runtime."
        ),
    )
    AGENTFLOW_RUNTIME_SESSION_AUDIENCE: str | None = Field(
        default=None,
        description=(
            "Audience stamped on new runtime session tokens; the built-in agentflow-api audience stays accepted. None "
            "uses agentflow-api."
        ),
    )
    AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS: int = Field(
        default=3600, description="Lifetime in seconds of issued runtime session tokens, clamped to 60..3600."
    )
    AGENTFLOW_RUNTIME_SESSION_SCOPES: str | None = Field(
        default=None,
        description=(
            "Space-separated scopes for runtime sessions issued to users; None grants agentflow:conversations and "
            "agentflow:agent:chat."
        ),
    )
    AGENTFLOW_TENANT_ROUTING_MODE: Literal["configured", "context"] = Field(
        default="configured",
        description=(
            "Tenant database selection: configured uses the standalone TENANT/URL setting; context requires an "
            "explicit request or worker tenant binding."
        ),
    )
    AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES: Annotated[
        int,
        Field(
            gt=0,
            le=256 * 1024 * 1024,
            description=(
                "Maximum size in bytes of a knowledge-base source document read by file tools or legacy extraction "
                "backfill (at most 256 MiB)."
            ),
        ),
    ] = 64 * 1024 * 1024

    # KB semantic search over the shared pgvector HNSW indexes
    # (framework/knowledge/vectordb/pgvector_db.py). ``hnsw.ef_search`` is the
    # query-time candidate list; each search raises it to at least the per-probe
    # candidate count and caps it at the MAX (pgvector accepts 1..1000).
    PGVECTOR_HNSW_EF_SEARCH: Annotated[
        int,
        Field(
            ge=1,
            le=1000,
            description=(
                "Minimum pgvector hnsw.ef_search for KB semantic search; raised to the per-probe candidate count, up "
                "to PGVECTOR_HNSW_EF_SEARCH_MAX."
            ),
        ),
    ] = 200
    PGVECTOR_HNSW_EF_SEARCH_MAX: Annotated[
        int,
        Field(
            ge=1,
            le=1000,
            description=(
                "Upper bound on pgvector hnsw.ef_search, and so on per-probe semantic candidates, for KB semantic "
                "search."
            ),
        ),
    ] = 1000
    # Upper bound on index tuples one iterative HNSW scan visits while it looks
    # for rows that pass the KB and metadata filters (``hnsw.max_scan_tuples``).
    PGVECTOR_HNSW_MAX_SCAN_TUPLES: Annotated[
        int,
        Field(
            ge=1,
            description=(
                "Maximum index tuples one iterative HNSW scan visits looking for rows that pass KB and metadata "
                "filters (hnsw.max_scan_tuples)."
            ),
        ),
    ] = 20000
    # Semantic candidate pool per probe: max(top_k * OVERFETCH, CANDIDATE_FLOOR).
    PGVECTOR_SEMANTIC_OVERFETCH: Annotated[
        int,
        Field(
            ge=1,
            description=(
                "Multiplier on top_k for the semantic candidate pool per probe: max(top_k * OVERFETCH, "
                "CANDIDATE_FLOOR)."
            ),
        ),
    ] = 4
    PGVECTOR_SEMANTIC_CANDIDATE_FLOOR: Annotated[
        int,
        Field(ge=1, description="Minimum semantic candidate pool per probe: max(top_k * OVERFETCH, CANDIDATE_FLOOR)."),
    ] = 64
    # Upper bound on ANN probes in one KB search statement (queries x embedding spaces x probed vector columns).
    PGVECTOR_MAX_SEARCH_PROBES: Annotated[
        int,
        Field(
            ge=1,
            description=(
                "Most ANN probes one KB search statement runs. Every semantic list keeps its body-embedding probe; "
                "title/field probes are dropped lightest-weight first to stay under the cap."
            ),
        ),
    ] = 32
    # Renormalized title/field blend weight at which that term gets its own ANN probe.
    PGVECTOR_FIELD_PROBE_MIN_WEIGHT: Annotated[
        float,
        Field(
            gt=0.0,
            le=1.0,
            description=(
                "Renormalized title/field blend weight at which that field gets its own ANN probe in KB semantic "
                "search."
            ),
        ),
    ] = 0.15

    # Dev Mode - ONLY enable in development/testing, never in production
    # When enabled, auth is bypassed and a mock dev user is used
    DEV_AUTH_BYPASS: StrictEnvBool = Field(
        default=False,
        description=(
            "Development only: requests without a bearer token act as the mock dev user; startup fails outside local "
            "development."
        ),
    )
    SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED: StrictEnvBool = Field(
        default=True,
        description=(
            "Compatibility switch letting sandboxed code read raw integration credentials; false makes such reads fail "
            "in favour of integration.client."
        ),
    )

    LOCAL_DEVELOPMENT: StrictEnvBool = Field(
        default=False,
        description=(
            "Enable local-only conveniences such as the default localhost CORS regex and local runtime session key; "
            "refused in production-like environments."
        ),
    )

    # Environment (dev, staging, prod) - used for S3 bucket naming
    ENVIRONMENT: str = Field(
        default="dev",
        description=(
            "Deployment environment name (e.g. dev, prod); used in S3 bucket, secret and Redis key names and to select "
            "environment-specific policy."
        ),
    )

    # Datadog
    DD_TRACE_ENABLED: StrictEnvBool = Field(
        default=False,
        description=(
            "Datadog APM tracing and DogStatsD metrics; the runtime reads DD_TRACE_ENABLED directly from the "
            "environment in the same boolean dialect."
        ),
    )
    DD_DOGSTATSD_PORT: int = Field(default=8125, ge=1, le=65535, description="DogStatsD UDP port for Datadog metrics.")
    DD_LLMOBS_ENABLED: StrictEnvBool = Field(
        default=False,
        description="Datadog LLM Observability; the runtime reads DD_LLMOBS_ENABLED directly from the environment.",
    )
    DD_LLMOBS_CAPTURE_CONTENT: StrictEnvBool = Field(
        default=False,
        description=(
            "Capture raw prompt and tool content in Datadog LLM Observability spans; when off, traces are recorded "
            "without content."
        ),
    )

    # Slack Agent OAuth / Events API. Tenant Slack app credentials are stored
    # encrypted per binding in slack_bots; SLACK_SIGNING_SECRET is only for the
    # legacy shared callback route.
    SLACK_SIGNING_SECRET: SecretStr | None = Field(
        default=None,
        description=(
            "Signing secret verifying requests on the legacy shared Slack events and interactivity route; tenant Slack "
            "apps use their own stored secrets."
        ),
    )
    SLACK_REDIRECT_URI: str | None = Field(
        default=None,
        description=(
            "Default Slack OAuth redirect URI reported in Slack settings; prefer passing the host app callback when "
            "creating the install URL."
        ),
    )
    SLACK_USER_LINK_REDIRECT_URIS: str | None = Field(
        default=None,
        description=(
            "Comma-separated exact callback allowlist for Sign in with Slack user self-linking; None allows no "
            "callbacks."
        ),
    )
    SLACK_EVENT_TENANTS: str | None = Field(
        default=None,
        description=(
            "Comma-separated tenant databases the Slack HTTP dispatcher may scan for installs, besides the process "
            "tenant settings."
        ),
    )
    SLACK_EVENT_MAX_AGE_SECONDS: int = Field(
        default=300,
        description="Maximum age in seconds of a signed Slack request timestamp before the request is rejected.",
    )
    SLACK_SOCKET_MODE_CONCURRENCY: int = Field(
        default=8, description="Maximum events each Slack Socket Mode bot connection handles concurrently."
    )
    SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS: int = Field(
        default=30,
        description="Seconds the Slack Socket Mode worker waits before reconnecting a dropped connection (at least 1).",
    )
    SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS: int = Field(
        default=60,
        description=(
            "Seconds between Slack Socket Mode tenant discovery scans, also the retry delay for dormant bots (at least "
            "1)."
        ),
    )
    SLACK_BROAD_MENTION_POLICY: str = Field(
        default="block",
        description=(
            "Outbound Slack broad mentions such as @here and @channel: allow sends them as-is; any other value renders "
            "them as literal text."
        ),
    )
    SLACK_BOT_SCOPES: str = Field(
        default="app_mentions:read,assistant:write,channels:history,channels:read,chat:write,files:read,"
        "groups:history,groups:read,im:history,im:read,im:write,mpim:history,mpim:read,"
        "usergroups:read,users:read,users:read.email",
        description=(
            "Comma-separated bot scopes requested for Slack app installs when the tenant's Slack app settings name "
            "none."
        ),
    )
    SLACK_USER_SCOPES: str | None = Field(
        default=None,
        description=(
            "Comma-separated optional Slack user-token scopes requested at install; must not include openid, profile "
            "or email."
        ),
    )

    # MCP OAuth — exact-origin allowlist for interactive authorization redirect
    # URIs (comma-separated, e.g. "https://app.example.com,https://admin.example.com").
    # Empty derives the callback origin from MCP_OAUTH_PUBLIC_CALLBACK_URL, or from
    # AGENT_MCP_PUBLIC_BASE_URL + /api/v1/mcp/oauth/callback. Explicit outbound OAuth
    # configuration is validated at startup; installed tenants are checked at pre-warm.
    MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS: str = Field(
        default="",
        description=(
            "Comma-separated MCP OAuth redirect origin allowlist (exact or https single-label wildcard); empty allows "
            "only the callback's origin."
        ),
    )
    MCP_OAUTH_PUBLIC_CALLBACK_URL: str = Field(
        default="",
        description=(
            "Public MCP OAuth callback URL registered with providers; empty uses AGENT_MCP_PUBLIC_BASE_URL + "
            "/api/v1/mcp/oauth/callback."
        ),
    )
    # App origins whose pages may receive the provider code from the MCP OAuth
    # callback and complete the flow as the signed-in user (comma-separated, same
    # exact/wildcard rules as MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS). Empty derives the
    # tenant origin from AGENTFLOW_WEB_BASE_URL; missing both is a configuration error.
    MCP_OAUTH_COMPLETION_ORIGINS: str = Field(
        default="",
        description=(
            "App origins whose pages complete MCP OAuth flows as the signed-in user; empty derives the tenant origin "
            "from AGENTFLOW_WEB_BASE_URL."
        ),
    )

    # Account connections (provider OAuth). The provider redirects to
    # CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL (AgentFlow's /connections/oauth/callback),
    # which hands the code to an app page under one of
    # CONNECTIONS_OAUTH_COMPLETION_ORIGINS (same exact/wildcard rules as
    # MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS). CONNECTIONS_OAUTH_STATE_SIGNING_SECRET
    # signs flow state and is separate from ENCRYPTION_KEY. Starting a flow
    # requires all three; the start endpoint returns 503 connection_oauth_not_configured.
    CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL: str = Field(
        default="",
        description=(
            "Public AgentFlow callback URL providers redirect to for account-connection OAuth; empty makes flow starts "
            "return 503."
        ),
    )
    CONNECTIONS_OAUTH_COMPLETION_ORIGINS: str = Field(
        default="",
        description=(
            "App origins (exact or wildcard) whose pages complete account-connection OAuth flows; empty makes flow "
            "starts return 503."
        ),
    )
    CONNECTIONS_OAUTH_STATE_SIGNING_SECRET: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Secret signing account-connection OAuth flow state, separate from ENCRYPTION_KEY; empty makes flow starts "
            "return 503."
        ),
    )

    # Hosts that HTML canvases may load https:// images from (comma-separated
    # lowercase hostnames, e.g. "assets.example.com"). The canvas
    # validator, the model-facing sandbox contract, and the renderer's CSP
    # img-src (served by GET /api/v1/features) all read this one list. Never
    # list a host that serves user- or third-party-controlled content: an image
    # URL on such a host is a data exfiltration channel.
    HTML_CANVAS_IMAGE_HOSTS: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(),
        description=(
            "Lowercase hostnames HTML canvases may load https images from (comma-separated); never list hosts serving "
            "user-controlled content."
        ),
    )

    # Detached chat runs keep executing after the browser's SSE connection
    # closes so the answer persists for reconnect via the recovery stream.
    # While detached (no SSE subscriber: neither the originating relay nor a
    # recovery-stream reconnect), the run is cancelled only if it makes no
    # progress — emits no new event — for this many continuous seconds. A
    # detached run that keeps emitting survives indefinitely: this is an
    # inactivity timeout for abandoned runs, NOT a duration cap, so long
    # autonomous jobs are not killed merely for being long while the user is
    # away. Any (re)attach disarms the inactivity timer.
    DETACHED_RUN_IDLE_CANCEL_SECONDS: float = Field(
        default=120,
        description=(
            "Seconds a detached chat run (no SSE subscriber) may emit no events before it is cancelled; an inactivity "
            "timeout, not a duration cap."
        ),
    )

    # Conservative wall-clock safety net against an abandoned-but-still-
    # emitting runaway detached run (e.g. an infinite tool loop that keeps
    # producing events so the inactivity timer above never trips). This is
    # NOT a normal-operation limit — the default is deliberately generous
    # (6h). Independent of subscriber state and of the inactivity timer:
    # even an actively-emitting detached run is cancelled once wall-clock
    # since run start exceeds this ceiling.
    DETACHED_RUN_HARD_CEILING_SECONDS: float = Field(
        default=21600,
        description=(
            "Wall-clock ceiling in seconds since start after which a detached chat run is cancelled, even while it is "
            "still emitting."
        ),
    )

    @property
    def http_worker_count(self) -> int:
        for count in (self.UVICORN_WORKERS, self.WEB_CONCURRENCY, self.GUNICORN_WORKERS):
            if count is not None:
                return count
        return 1

    @field_validator(
        "WORKER_MODE", "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL", "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL", mode="before"
    )
    @classmethod
    def _optional_process_policy(cls, value: object) -> object:
        return value.strip().lower() or None if isinstance(value, str) else value

    @field_validator("AGENTFLOW_CHAT_SERVICE_TIER", "AGENTFLOW_BACKGROUND_SERVICE_TIER", mode="before")
    @classmethod
    def _optional_service_tier(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("AGENTFLOW_PYODIDE_DIR", "SUGARBUN_CLI", "BUCKET_PREFIX", mode="before")
    @classmethod
    def _optional_installation_path(cls, value: object) -> object:
        return value.strip() or None if isinstance(value, str) else value

    @field_validator("INTERIM_WAKE_CONCURRENCY", "CONVERSATION_WAKE_BUDGET", mode="before")
    @classmethod
    def _exact_wake_limit(cls, value: object) -> object:
        if isinstance(value, str) and (not value.isascii() or not value.isdecimal()):
            raise ValueError("Wake limits must be positive ASCII integers")
        if isinstance(value, bool):
            raise ValueError("Wake limits must be positive integers")
        return value

    @field_validator("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", mode="before")
    @classmethod
    def _prior_turn_cache_threshold(cls, value: object) -> object:
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                raise PydanticUseDefault()
            if not raw.isascii() or not raw.isdecimal():
                raise ValueError("Prior-turn cache threshold must be a positive ASCII integer")
        return value

    @field_validator("ENCRYPTION_KEY", mode="before")
    @classmethod
    def _validate_encryption_key(cls, value: object) -> object:
        if isinstance(value, str):
            if not value:
                return None
            parse_master_key(value)
        return value

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _parse_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("CORS_ALLOWED_ORIGIN_REGEX")
    @classmethod
    def _validate_cors_origin_regex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error:
                raise ValueError("CORS_ALLOWED_ORIGIN_REGEX must be a valid regular expression") from None
        return value

    @field_validator("HTML_CANVAS_IMAGE_HOSTS", mode="before")
    @classmethod
    def _parse_html_canvas_image_hosts(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if not value:
            return ()
        hosts = tuple(value.split(","))
        for index, host in enumerate(hosts):
            if not _HOSTNAME_RE.fullmatch(host):
                raise ValueError(f"HTML_CANVAS_IMAGE_HOSTS[{index}] is not a lowercase DNS hostname")
        if len(set(hosts)) != len(hosts):
            raise ValueError("HTML_CANVAS_IMAGE_HOSTS lists a host more than once")
        return hosts


LOCAL_DEVELOPMENT_ENVIRONMENTS = {"dev", "development", "test", "testing", "local"}
PRODUCTION_LIKE_ENVIRONMENTS = {"prod", "production", "prod-next", "stage", "staging"}


def local_development_features_enabled() -> bool:
    """Return true only when local-only convenience features may be enabled."""
    return bool(settings.LOCAL_DEVELOPMENT)


def production_like_environment() -> bool:
    """Return true for environments that must fail closed for security controls."""
    return settings.ENVIRONMENT.strip().lower() in PRODUCTION_LIKE_ENVIRONMENTS


# Invalid installation configuration must fail startup in every environment. A deprecated auth setting set together with
# its replacement fails first, naming both (Settings reads variable names case-insensitively).
check_renamed_auth_settings({name.upper() for name in os.environ})
check_agent_mcp_login_settings({name.upper() for name in os.environ})
settings = Settings()

# Guard: DEV_AUTH_BYPASS must never be enabled in production
if settings.DEV_AUTH_BYPASS and not local_development_features_enabled():
    raise RuntimeError(
        "DEV_AUTH_BYPASS=true is not allowed without LOCAL_DEVELOPMENT=true. "
        "This setting bypasses authentication and must only be used in dev/test environments."
    )


def _validate_production_security_config() -> None:
    if not production_like_environment():
        return
    if settings.LOCAL_DEVELOPMENT:
        raise RuntimeError("LOCAL_DEVELOPMENT=true is not allowed in production-like environments")
    if settings.DEV_AUTH_BYPASS:
        raise RuntimeError("DEV_AUTH_BYPASS=true is not allowed in production-like environments")
    # User auth: a custom admin provider, a trusted user issuer list or a complete static-key issuer. Machine auth: a
    # trusted M2M issuer list while legacy M2M auth is on and no custom machine provider replaces it. The deprecated
    # AUTH0_* lists still count.
    required: dict[str, object] = {"ENCRYPTION_KEY": settings.ENCRYPTION_KEY}
    if settings.AGENTFLOW_ADMIN_AUTH_PROVIDER == DEFAULT_PROVIDER_ID:
        required[
            "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS (or the deprecated AUTH0_USER_TRUSTED_ISSUER_AUDIENCES) or "
            "AGENTFLOW_AUTH_STATIC_*"
        ] = (
            settings.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS
            or settings.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES
            or static_key_issuer(settings)
        )
    if settings.AGENTFLOW_LEGACY_M2M_AUTH_ENABLED and settings.AGENTFLOW_MACHINE_AUTH_PROVIDER == DEFAULT_PROVIDER_ID:
        required["AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS (or the deprecated AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES)"] = (
            settings.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS or settings.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES
        )
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "Production-like environments require security configuration for: " + ", ".join(sorted(missing))
        )


_validate_production_security_config()
# Trusted-issuer JSON, overlaps between verifier families and the tenant claim fail startup in every environment;
# overlaps involving only a deprecated AUTH0_* list are reported as warnings at application startup.
AUTH_ISSUER_OVERLAP_WARNINGS = validate_auth_configuration(
    settings, local_development=local_development_features_enabled(), production_like=production_like_environment()
)
