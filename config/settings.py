"""
Application configuration.
Constants are defined BEFORE imports to avoid circular dependencies.
"""

from dataclasses import dataclass
import math
import os
from typing import Annotated, Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from framework.logging.enhanced_logger import get_logger

# Load .env before any module-level os.environ reads so required vars defined
# in the .env file are visible to settings constants below.
load_dotenv()

# Set this as early as possible in the application lifecycle
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def _positive_int_env(name: str, default: str) -> int:
    """Read a positive integer environment setting, failing fast on bad values."""
    value = int(os.getenv(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _model_catalog_snapshot_write_schema_version_env() -> int:
    """Select the reviewed persisted-catalog writer without implicit coercion."""
    name = "MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION"
    raw = os.getenv(name, "7")
    if raw not in {"7", "8"}:
        raise ValueError(f"{name} must be exactly 7 or 8")
    return int(raw)


def _bounded_positive_int_env(name: str, default: str, *, maximum: int) -> int:
    """Read a positive integer capped by a code-owned operational safety limit."""
    value = _positive_int_env(name, default)
    if value > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return value


def _model_env(name: str, default: str) -> str:
    """Read an import-time model override with a caller-owned fallback."""
    return os.getenv(name, default)


def _unit_fraction_env(name: str, default: str) -> float:
    """Read a float in the inclusive ``[0.0, 1.0]`` range, failing fast on bad values."""
    value = float(os.getenv(name, default))
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be a float in [0.0, 1.0]")
    return value


_PLATFORM_CATALOG_CREDENTIAL_PROVIDER_IDS = frozenset({"anthropic", "google", "openai", "openrouter", "xai"})


def _platform_catalog_credential_providers() -> frozenset[str]:
    """Read providers whose platform credentials may enrich the global model catalog."""
    name = "AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS"
    raw = os.getenv(name)
    if raw is None or raw == "":
        return frozenset()
    providers = raw.split(",")
    if any(not provider or provider != provider.strip() or provider != provider.lower() for provider in providers):
        raise ValueError(f"{name} must be a comma-separated list of exact lowercase provider IDs")
    if len(set(providers)) != len(providers):
        raise ValueError(f"{name} cannot contain duplicate provider IDs")
    unsupported = sorted(set(providers) - _PLATFORM_CATALOG_CREDENTIAL_PROVIDER_IDS)
    if unsupported:
        raise ValueError(
            f"{name} supports only authenticated catalog providers "
            f"{sorted(_PLATFORM_CATALOG_CREDENTIAL_PROVIDER_IDS)}; got {unsupported}"
        )
    return frozenset(providers)


def _positive_finite_float_env(name: str, default: str) -> float:
    """Read a strictly positive, finite float setting, failing fast on bad values.

    ``float()`` accepts ``inf`` and ``nan``, and a budget cap holding either is
    not enforcement with an unusual limit — it is enforcement silently switched
    off. The reservation script admits while ``recorded + reserved < cap``, so
    ``inf`` admits every request and ``nan`` makes every comparison false. A cap
    ``<= 0`` refuses every request. None of the three is a supported budget, so
    they are rejected here rather than being discovered at dispatch.
    """
    value = float(os.getenv(name, default))
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite float greater than 0")
    return value


def _optional_deadline_seconds_env(name: str) -> float | None:
    """Read an opt-in deadline in seconds; unset, empty, or ``0`` means no deadline.

    A negative or non-finite value is a typo rather than a choice, so it fails
    fast instead of silently becoming "no deadline" or "expire immediately".
    """
    value = float(os.getenv(name) or "0")
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a finite number of seconds, or 0 to disable")
    return value or None


# A tenant-specific app host spells its tenant label as this placeholder; the
# current_conversation block fills it from authenticated runtime context.
WEB_BASE_URL_TENANT_PLACEHOLDER = "{tenant}"


def _web_base_url_env() -> str | None:
    """Read the externally reachable web app origin used to build conversation deep links."""
    name = "AGENTFLOW_WEB_BASE_URL"
    raw = os.getenv(name)
    if raw is None:
        return None
    if raw != raw.strip():
        raise ValueError(f"{name} must not contain surrounding whitespace")
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid URL origin") from exc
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


# ============ LLM CONFIG DATACLASS ============
@dataclass(frozen=True)
class LLMConfig:
    """Immutable LLM configuration."""

    model: str
    temperature: float
    max_tokens: int | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None

    def to_dict(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {"model": self.model, "temperature": self.temperature}
        if self.max_tokens is not None:
            cfg["max_tokens"] = self.max_tokens
        if self.top_p is not None:
            cfg["top_p"] = self.top_p
        if self.frequency_penalty is not None:
            cfg["frequency_penalty"] = self.frequency_penalty
        if self.presence_penalty is not None:
            cfg["presence_penalty"] = self.presence_penalty
        return cfg


# ============ LLM CONFIGURATIONS ============
DEFAULT_AGENT_MAX_TOKENS = 16384
_AGENT_LLM = LLMConfig(
    "openai/gpt-5.4",
    1.0,
    DEFAULT_AGENT_MAX_TOKENS,
)
_TOOL_LLM = LLMConfig("openai/gpt-5.4-mini", 0.0)
_ENRICHMENT_LLM = LLMConfig("openai/gpt-5.4-mini", 1.0, 4096)
_AUTOCOMPLETE_LLM = LLMConfig("openai/gpt-5.4-mini", 0.7, 100)
_REFLECTION_LLM = LLMConfig("openai/gpt-5.4-mini", 0.0, 1024)
_TITLE_LLM = LLMConfig("openai/gpt-5.4-mini", 0.3, 100)
_GOAL_JUDGE_LLM = LLMConfig(_model_env("DEFAULT_GOAL_JUDGE_LLM_MODEL", _TOOL_LLM.model), 0.0, 1400)
_RECOMMENDER_LLM = LLMConfig(_REFLECTION_LLM.model, 0.0, 512)
_TRANSCRIPT_SUMMARY_LLM = LLMConfig("openai/gpt-5.4-mini", 0.0, 8192)
_QUERY_PROCESSOR_LLM = LLMConfig("openai/gpt-5.4-mini", 0.3, 300)
_GUARDRAIL_LLM = LLMConfig(_TOOL_LLM.model, 0.0, 1024)

# Scalar exports for callers that need one field; dict exports below are the full config shape.
DEFAULT_AGENT_LLM_MODEL = _AGENT_LLM.model
DEFAULT_AGENT_LLM_TEMPERATURE = _AGENT_LLM.temperature
DEFAULT_TOOL_LLM_MODEL = _TOOL_LLM.model
DEFAULT_TOOL_LLM_TEMPERATURE = _TOOL_LLM.temperature
DEFAULT_TOOL_MAX_TOKENS = 20480
DEFAULT_ENRICHMENT_LLM_MODEL = _ENRICHMENT_LLM.model
DEFAULT_ENRICHMENT_LLM_TEMPERATURE = _ENRICHMENT_LLM.temperature
DEFAULT_ENRICHMENT_MAX_TOKENS = _ENRICHMENT_LLM.max_tokens
DEFAULT_REFLECTION_LLM_MODEL = _REFLECTION_LLM.model
DEFAULT_TITLE_LLM_MODEL = _TITLE_LLM.model
DEFAULT_TITLE_LLM_TEMPERATURE = _TITLE_LLM.temperature
DEFAULT_TITLE_MAX_TOKENS = _TITLE_LLM.max_tokens
DEFAULT_GOAL_JUDGE_LLM_MODEL = _GOAL_JUDGE_LLM.model
DEFAULT_GOAL_JUDGE_LLM_TEMPERATURE = _GOAL_JUDGE_LLM.temperature
DEFAULT_GOAL_JUDGE_MAX_TOKENS = _GOAL_JUDGE_LLM.max_tokens
DEFAULT_RECOMMENDER_LLM_TEMPERATURE = _RECOMMENDER_LLM.temperature
DEFAULT_RECOMMENDER_MAX_TOKENS = _RECOMMENDER_LLM.max_tokens
DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE = _AUTOCOMPLETE_LLM.temperature
DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL = _TRANSCRIPT_SUMMARY_LLM.model
DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE = _TRANSCRIPT_SUMMARY_LLM.temperature
DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS = _TRANSCRIPT_SUMMARY_LLM.max_tokens
DEFAULT_QUERY_PROCESSOR_LLM_MODEL = _QUERY_PROCESSOR_LLM.model
DEFAULT_QUERY_PROCESSOR_LLM_TEMPERATURE = _QUERY_PROCESSOR_LLM.temperature
DEFAULT_QUERY_PROCESSOR_MAX_TOKENS = _QUERY_PROCESSOR_LLM.max_tokens
DEFAULT_GUARDRAIL_LLM_MODEL = _GUARDRAIL_LLM.model
DEFAULT_GUARDRAIL_LLM_TEMPERATURE = _GUARDRAIL_LLM.temperature
DEFAULT_GUARDRAIL_MAX_TOKENS = _GUARDRAIL_LLM.max_tokens

# Dict exports (primary consumption pattern for tool/agent code)
DEFAULT_AGENT_LLM_CONFIG = _AGENT_LLM.to_dict()
DEFAULT_TOOL_LLM_CONFIG = _TOOL_LLM.to_dict()
DEFAULT_REFLECTION_LLM_CONFIG = _REFLECTION_LLM.to_dict()
DEFAULT_GUARDRAIL_REQUEST_TIMEOUT = _positive_int_env("GUARDRAIL_LLM_TIMEOUT_SECONDS", "15")
DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT = _positive_int_env("GUARDRAIL_BACKGROUND_LLM_TIMEOUT_SECONDS", "120")
GOAL_FEATURE_TENANT_ALLOWLIST = frozenset(
    tenant.strip() for tenant in os.getenv("GOAL_FEATURE_TENANT_ALLOWLIST", "syncly").split(",") if tenant.strip()
)
GOAL_CONTINUATION_STALE_AFTER_SECONDS = int(os.getenv("GOAL_CONTINUATION_STALE_AFTER_SECONDS", str(7 * 24 * 60 * 60)))
GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS = int(os.getenv("GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS", "300"))
GOAL_CONTINUATION_RECONCILE_LIMIT = int(os.getenv("GOAL_CONTINUATION_RECONCILE_LIMIT", "25"))
GOAL_ATTENTION_NUDGE_AFTER_SECONDS = int(
    os.getenv("GOAL_ATTENTION_NUDGE_AFTER_SECONDS", str(GOAL_CONTINUATION_STALE_AFTER_SECONDS))
)
GOAL_ATTENTION_REMINDER_AFTER_SECONDS = int(os.getenv("GOAL_ATTENTION_REMINDER_AFTER_SECONDS", str(2 * 24 * 60 * 60)))
GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS = int(os.getenv("GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS", str(3 * 24 * 60 * 60)))
GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS = int(os.getenv("GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS", "3"))
GOAL_BACKGROUND_JOB_MAX_ATTEMPTS = int(os.getenv("GOAL_BACKGROUND_JOB_MAX_ATTEMPTS", "3"))
GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS = _positive_int_env("GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS", "3600")
GOAL_MAX_BACKGROUND_TURNS_PER_DAY = _positive_int_env("GOAL_MAX_BACKGROUND_TURNS_PER_DAY", "20")
GOAL_MAX_BACKGROUND_TURNS_TOTAL = _positive_int_env("GOAL_MAX_BACKGROUND_TURNS_TOTAL", "200")
GOAL_JUDGE_MODE = os.getenv("GOAL_JUDGE_MODE", "always")
if GOAL_JUDGE_MODE not in {"always", "sample", "off"}:
    raise ValueError("GOAL_JUDGE_MODE must be one of always, sample, off")
GOAL_JUDGE_SAMPLE_RATE = _unit_fraction_env("GOAL_JUDGE_SAMPLE_RATE", "0.2")


# ============ CONCURRENCY DEFAULTS ============
DEFAULT_CONCURRENCY_LIMIT = 10  # asyncio.Semaphore bound for parallel I/O
# Work items (a candidate turn and then its judge turns) one evaluation job keeps in flight; the
# worker claims the next item as each finishes. Concurrent provider calls stay bounded per process
# by LLM_CONCURRENCY_LIMIT and every call is still admitted against the user, tenant and run budgets.
EVALUATION_CANDIDATE_CONCURRENCY_LIMIT = _positive_int_env("EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", "8")
# Wall-clock limit on one evaluation candidate or judge chat, including delegated sub-agents.
# On expiry the harness cancels the chat and records the attempt as ``evaluation_timeout``.
AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS = _positive_int_env("AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS", "600")

# ============ TOOL THREADPOOL SIZING ============
# Blocking sync tools run on threads so they don't pin the event loop. They
# must NOT share the asyncio default ThreadPoolExecutor (min(32, cpu+4) ≈ 8–12
# threads on prod), which is also used by run_with_timeout and every other
# run_in_executor(None, …): ~12 concurrent blocking sync tools (any tenant)
# would starve all other offloaded work, causing unrelated requests to spend
# timeout budget while queued behind tools. These pools are app-owned,
# generously sized, and shut down with the application. Two separate pools so
# a sandbox storm can't starve native tools and vice versa. Bounding them is
# also the err#3 mitigation: sync tools run on uncancellable threads, so a
# finite pool caps how many leaked/abandoned tool threads can accumulate
# across cancel/timeout (a best-effort bound — threads are never forcibly
# killed).
TOOL_THREADPOOL_MAX_WORKERS = int(os.getenv("TOOL_THREADPOOL_MAX_WORKERS", "96"))
SANDBOX_TOOL_THREADPOOL_MAX_WORKERS = int(os.getenv("SANDBOX_TOOL_THREADPOOL_MAX_WORKERS", "32"))

# ============ TIMEOUT AND RETRY CONFIGURATIONS ============
DEFAULT_EXECUTABLE_TIMEOUT = 300  # 5 minutes — base Executable class default
DEFAULT_TOOL_TIMEOUT = 300  # 5 minutes
DEFAULT_LLM_TIMEOUT = 300  # 5 minutes — total budget for an LLM turn

# Long-running artifact tools have larger tool-level execution budgets but still
# use the shared LiteLLM service underneath. Keep the global provider request
# timeout short for normal chat while letting those tools opt into a larger
# per-request window.
LLM_LONG_TOOL_REQUEST_TIMEOUT = float(os.getenv("LLM_LONG_TOOL_REQUEST_TIMEOUT", "240"))

# Idle timeout applied to the gap *between* streamed chunks, after the first
# chunk has arrived. ``DEFAULT_LLM_TIMEOUT`` only bounds stream *opening* (the
# ``asyncio.wait_for`` around ``create_response``); once the provider starts
# streaming, a stalled connection that never sends another chunk would
# otherwise hang the chat forever. This bounds the inter-chunk gap so a wedged
# provider fails fast instead of pinning a global LLM concurrency slot.
# On the Responses path the gap is measured between *raw Responses events*,
# not adapted chunks — the stream adapter legitimately consumes events for
# long stretches without yielding (tool-call argument accumulation, reasoning
# without summary text), and that silence is not a stall.
# Distinct from (and much smaller than) the 300s total budget, but large
# enough to absorb the bursty token cadence of tool-heavy generations.
LLM_STREAM_IDLE_TIMEOUT = float(os.getenv("LLM_STREAM_IDLE_TIMEOUT", "60"))

# Separate, larger budget for the gap *before the first chunk* — the window
# where the provider is doing server-side work that emits nothing on the wire
# (o-series high reasoning effort, large Anthropic extended-thinking blocks,
# long tool-planning preambles). Applying the tight inter-chunk
# ``LLM_STREAM_IDLE_TIMEOUT`` here would abort legitimate long reasoning, so
# the pre-first-chunk wait gets its own, more generous bound. Still finite so
# a provider that never responds at all can't pin a slot indefinitely.
LLM_STREAM_FIRST_CHUNK_TIMEOUT = float(os.getenv("LLM_STREAM_FIRST_CHUNK_TIMEOUT", "300"))

# Interactive streaming-open retry policy (single source of truth).
#
# litellm's *internal* retries are disabled (num_retries=0) on the interactive
# streaming chat/responses path; that path's retries are owned by ONE jittered
# RetryManager layer wrapping the stream *open* only. This removes the
# stacking/no-jitter/zero-delay failure modes of litellm's per-exception
# retry strategy and gives the hot path the jitter the codebase already wants
# (one philosophy, no double-retry).
#
# Constraints baked into the defaults:
#  - The streaming path holds a global LLM concurrency slot for the whole
#    request, so retries must stay cheap and the slot must be released before
#    any backoff (the open is retried *around* the slot, not inside it). Keep
#    attempts low on the latency-sensitive chat path.
#  - The whole sequence (all opens + jittered backoffs) must fit inside the
#    agent's DEFAULT_LLM_TIMEOUT total turn budget; LLM_STREAM_RETRY_MAX_TOTAL
#    is the wall-clock ceiling enforced via tenacity stop_after_delay, well
#    inside the 300s envelope.
#  - Only idempotent transient provider failures are retried (rate limit /
#    timeout / connection / 5xx); non-transient errors
#    (ContextWindowExceeded / Auth / budget) propagate immediately.
LLM_STREAM_RETRY_MAX_ATTEMPTS = int(os.getenv("LLM_STREAM_RETRY_MAX_ATTEMPTS", "3"))
LLM_STREAM_RETRY_BASE_DELAY = float(os.getenv("LLM_STREAM_RETRY_BASE_DELAY", "0.5"))
LLM_STREAM_RETRY_BACKOFF_FACTOR = float(os.getenv("LLM_STREAM_RETRY_BACKOFF_FACTOR", "2.0"))
LLM_STREAM_RETRY_MAX_DELAY = float(os.getenv("LLM_STREAM_RETRY_MAX_DELAY", "8.0"))
LLM_STREAM_RETRY_MAX_TOTAL = float(os.getenv("LLM_STREAM_RETRY_MAX_TOTAL", "30.0"))

DEFAULT_TOOL_MAX_RETRIES = 3
DEFAULT_TOOL_RETRY_DELAY = 1.0
DEFAULT_TOOL_BACKOFF_FACTOR = 2.0

# ============ LLM CONCURRENCY ============
# Cap on concurrent outbound LLM calls per LiteLLMService instance. Originally
# set to 30 to prevent TCP connection thrashing against OpenAI/Anthropic during
# burst traffic. Since the shared HTTP/2 client landed, the connection-churn
# motivation is weaker — we can afford more concurrency as long as providers'
# rate limits allow. Bumping this requires matching the tenant's provider tier:
#   - OpenAI Tier 2: 500 RPM / 30k TPM → 50 concurrent is safe
#   - Anthropic Tier 2: 1000 RPM / 40k TPM → 60 concurrent is safe
# Tune via LLM_CONCURRENCY_LIMIT env var; log line at service init shows the
# effective value so ops can confirm it's wired correctly.
DEFAULT_LLM_CONCURRENCY_LIMIT = int(os.getenv("LLM_CONCURRENCY_LIMIT", "30"))
# Usage-budget reads and durable usage writes share each tenant's SQLAlchemy
# pool with request traffic. Keep their independent admission limit below the
# default pool size (DB_POOL_SIZE=5 with DB_MAX_OVERFLOW=0) so batch fan-out
# cannot consume every checkout slot. 2 was sized against a spend read that
# scanned the tenant-month of llm_usage_events and held its slot for the whole
# scan; the tenant_month_spend counter makes it a primary-key lookup, so a slot
# is now held briefly enough to admit more of them without starving requests.
DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY = _positive_int_env("LLM_ACCOUNTING_DB_CONCURRENCY", "4")

# Shared, cross-replica request-per-minute limits for outbound LLM calls. A
# value <= 0 disables that limiter; the local semaphore above still provides
# per-process backpressure.
LLM_RATE_LIMIT_RPM_PER_TENANT = int(os.getenv("LLM_RATE_LIMIT_RPM_PER_TENANT", "0"))
LLM_RATE_LIMIT_RPM_PER_USER = int(os.getenv("LLM_RATE_LIMIT_RPM_PER_USER", "0"))
HEAVY_ROUTE_RATE_LIMIT_RPM = int(os.getenv("AGENTFLOW_HEAVY_ROUTE_RPM", "30"))

# ============ UNATTENDED APPROVALS ============
# An approval requested by an automated (workflow) run waits this long for the
# owner (24 hours by default, A7) before it expires with a recorded timeout
# outcome. Bounded by the shared approval timeout contract (30..86400 seconds).
UNATTENDED_APPROVAL_TIMEOUT_SECONDS = int(os.getenv("AGENTFLOW_UNATTENDED_APPROVAL_TIMEOUT_SECONDS", "86400"))
if not 30 <= UNATTENDED_APPROVAL_TIMEOUT_SECONDS <= 86400:
    raise ValueError("AGENTFLOW_UNATTENDED_APPROVAL_TIMEOUT_SECONDS must be an integer between 30 and 86400")

# ============ PER-TENANT LLM BUDGET ============
_chat_budget_enforcement = os.getenv("AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", "false")
if _chat_budget_enforcement not in {"true", "false"}:
    raise ValueError("AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED must be true or false")
AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED = _chat_budget_enforcement == "true"
LLM_BUDGET_PER_TENANT = _positive_finite_float_env("LLM_BUDGET_PER_TENANT", "100.0")
LLM_BUDGET_PER_USER = _positive_finite_float_env("LLM_BUDGET_PER_USER", str(LLM_BUDGET_PER_TENANT))
LLM_BUDGET_PER_USER_ENABLED_DEFAULT = os.getenv("LLM_BUDGET_PER_USER_ENABLED_DEFAULT", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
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
USAGE_METRICS_SHARED_GATE = os.getenv("USAGE_METRICS_SHARED_GATE", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
LLM_BUDGET_RESERVATION_USD = float(os.getenv("LLM_BUDGET_RESERVATION_USD", "1.0"))
AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS = _positive_int_env(
    "AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS",
    "1000",
)
AGENTFLOW_BUDGET_GRANT_RETENTION_DAYS = _positive_int_env(
    "AGENTFLOW_BUDGET_GRANT_RETENTION_DAYS",
    "70",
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
# hold. After this the hold is released with an audited expiry; the call stays
# unknown and a late provider receipt still settles it.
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

# ============ LEGACY CATALOG MAINTENANCE ============
# Retained for offline verification and historical snapshot maintenance.
# Runtime startup does not refresh, project, restore, or poll database prices.
MODEL_CATALOG_AUTO_REFRESH = os.getenv("MODEL_CATALOG_AUTO_REFRESH", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
MODEL_CATALOG_REFRESH_INTERVAL_SECONDS = _positive_int_env("MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", "21600")
# Expand/contract activation boundary. Keep every deployment on schema 7 until
# all serving replicas report schema-8 reader support; setting this to 8 is a
# separately authorized rollout action.
MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION = _model_catalog_snapshot_write_schema_version_env()
# Offline snapshot projection only; paid runtime paths use code schedules.
MODEL_CATALOG_LITELLM_PROJECTION_ENABLED = os.getenv(
    "MODEL_CATALOG_LITELLM_PROJECTION_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}
# The retired URL is accepted only to exclude its database from tenant discovery.
AGENTFLOW_CONTROL_DATABASE_URL = os.getenv("AGENTFLOW_CONTROL_DATABASE_URL", "").strip()
AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS = _platform_catalog_credential_providers()
# Web app origin for conversation deep links (``<origin>/agent/c/<id>``); None when links are not configured.
WEB_BASE_URL = _web_base_url_env()
AGENTFLOW_RUNTIME_DIR = os.getenv("AGENTFLOW_RUNTIME_DIR", "/tmp/agentflow").strip() or "/tmp/agentflow"
MODEL_CATALOG_SNAPSHOT_PATH = os.getenv(
    "MODEL_CATALOG_SNAPSHOT_PATH", os.path.join(AGENTFLOW_RUNTIME_DIR, "model_catalog_snapshot.json")
).strip() or os.path.join(AGENTFLOW_RUNTIME_DIR, "model_catalog_snapshot.json")

# Background MCP OAuth token refresh worker. Proactively refreshes active,
# refreshable oauth credentials before they expire so the request path rarely
# pays the refresh round trip. Enabled by default, like the model-catalog
# refresh; set to false to disable on replicas that should not run it.
MCP_TOKEN_REFRESH_WORKER_ENABLED = os.getenv("MCP_TOKEN_REFRESH_WORKER_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS = _positive_int_env("MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS", "120")
# Refresh credentials that expire within this lead time on each scan.
MCP_TOKEN_REFRESH_LEAD_SECONDS = _positive_int_env("MCP_TOKEN_REFRESH_LEAD_SECONDS", "600")

# Per-user MCP tool projections are refreshed independently from OAuth tokens.
# Conversation startup performs a bounded refresh for selected MCP servers, and
# worker replicas keep active grants warm between conversations.
MCP_TOOL_PROJECTION_TTL_SECONDS = _positive_int_env("MCP_TOOL_PROJECTION_TTL_SECONDS", "900")
# A stale projection should trigger refresh, not immediately revoke access when
# the provider or refresh worker has a transient outage. Exact grant IDs and
# schema digests remain mandatory throughout this bounded grace period.
MCP_TOOL_PROJECTION_MAX_STALE_SECONDS = _positive_int_env("MCP_TOOL_PROJECTION_MAX_STALE_SECONDS", "86400")
MCP_TOOL_PROJECTION_CONVERSATION_LIMIT = _positive_int_env("MCP_TOOL_PROJECTION_CONVERSATION_LIMIT", "4")
MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED = os.getenv(
    "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}
MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS = _positive_int_env(
    "MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS", "60"
)
MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE = _positive_int_env("MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE", "100")
MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY = _positive_int_env("MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY", "8")

# ============ LLM REQUEST SNAPSHOTS ============
# Durable capture of the assembled request input (system/developer prefix,
# serialized tool schema, and the provider request) for every LLM call, enqueued
# via the same outbox path as the usage event. Default ON; set to false to disable
# capture entirely.
LLM_REQUEST_SNAPSHOT_ENABLED = os.getenv("LLM_REQUEST_SNAPSHOT_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# The llm_request_snapshot_reaper scheduled job deletes snapshot rows older than
# this, then sweeps any blob no longer referenced by a surviving snapshot.
LLM_REQUEST_SNAPSHOT_RETENTION_DAYS = _positive_int_env("LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", "30")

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

# ============ TRACE PHASES ============
# Waterfall/debug rows are profiling data, not conversation history.
# Datadog carries long-tail operational observability; this sidecar keeps
# short-term UI debugging data on its own retention clock.
AGENT_LAB_TRACE_PHASE_RETENTION_DAYS = _positive_int_env("AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", "21")

# ============ KNOWLEDGE BASE / RAG DEFAULTS ============
# Website-source ingestion runs as an in-process FastAPI BackgroundTasks job; a
# worker restart mid-crawl can strand the source at processing_status
# "queued"/"processing". The kb_processing_reaper removes unpublished
# provisional rows and marks refreshes of published indexes failed once their
# last status write is older than this threshold.
KB_PROCESSING_STALE_THRESHOLD_SECONDS = _positive_int_env("KB_PROCESSING_STALE_THRESHOLD_SECONDS", "1800")
DEFAULT_EMBEDDING_MODEL = "openai/text-embedding-3-small"


# Operational containment for both memory and Wiki maintenance. This does not
# disable interactive memory reads/writes or provider accounting settlement.
def _sleep_time_switch(name: str) -> bool:
    value = os.getenv(name, "false")
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be exactly true or false")
    return value == "true"


AGENTFLOW_SLEEP_TIME_ENABLED = _sleep_time_switch("AGENTFLOW_SLEEP_TIME_ENABLED")
# Resume newly active conversations separately from the historical recovery scan.
AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED = _sleep_time_switch("AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED")
# Evidence-based reconciliation of interrupted maintenance claims. It makes no
# provider call and can never complete an interval whose call is not shown to
# have settled, so it is independent of the two spend switches above; it still
# fails closed so a rollout can enable claim repair deliberately.
AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED = _sleep_time_switch("AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED")
DEFAULT_CHUNK_CONTEXT_MODEL = None
DEFAULT_ENABLE_SEMANTIC_CACHE = True
REDIS_URL: str | None = os.getenv("REDIS_URL")

# ============ AGENT EXECUTION DEFAULTS ============
DEFAULT_MAX_TURNS = 25
TURN_BUDGET_WARNING_REMAINING_TURNS = 2
DEFAULT_ENABLE_REFLECTION = False
# Single source of truth for the per-agent reflection attempt default. Matches
# the baseline schema's ``server_default="3"`` so no migration is needed; the
# DB column default, tenant bootstrap, sub-agent service, and agent-catalog
# upsert all reference this constant.
DEFAULT_MAX_REFLECTION_ATTEMPTS = 3
# Saturating ceiling for the per-agent ``max_reflection_attempts`` config knob.
# Configuration writes outside this bound are rejected so the stored value is
# always the exact caller-selected attempt count.
REFLECTION_ATTEMPTS_CEILING = 5
# Upper bound on the per-agent ``reflection_criteria`` rubric addendum. Writes
# beyond this length are rejected at the API boundary rather than truncated so
# the persisted rubric is always exactly what the caller supplied.
REFLECTION_CRITERIA_MAX_CHARS = 2000
# The reflection judge is a single blocking call on the critical path of a
# user-visible turn. It must fail fast rather than inherit the 300s request
# timeout — a slow judge would otherwise blank the UI for minutes before the
# fail-open fallback can run.
REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS = 25

# ============ CONVERSATION HISTORY MANAGEMENT ============
# Proactive compaction threshold as a percentage of the model's context window.
# After every LLM call, the actual provider-reported ``context_usage_percentage``
# is compared against this threshold; on exceed, the next iteration's history
# enters the memory manager before the next LLM call. The threshold path opts
# into background-first summarization when a refresh is needed; it does not
# promise a synchronous summary on every turn. This replaces the older 85%
# force-final-turn escape hatch — compaction preserves continued tool use
# instead of cutting off.
HISTORY_COMPACTION_THRESHOLD_PCT = float(os.getenv("HISTORY_COMPACTION_THRESHOLD_PCT", "90"))

# Recent-tail size after compaction. Used by both the proactive trigger and
# the reactive ``ContextWindowExceededError`` recovery path. Single source of
# truth — the same constant gates both paths so operators tune one knob.
HISTORY_KEEP_MESSAGES = int(os.getenv("HISTORY_KEEP_MESSAGES", "5"))

# Per-call token ceiling on the recent tail expressed as a fraction of the
# active model's context window. After ``_calculate_recent_count`` produces a
# count-based recent slice, ``fit_recent_tail_to_budget`` recursively shrinks
# it (oldest first, with tool-boundary protection) until the slice fits this
# token budget. Unknown model windows use a conservative bounded cap and emit
# a warning rather than allowing an uncapped tail.
HISTORY_RECENT_TAIL_PCT = float(os.getenv("HISTORY_RECENT_TAIL_PCT", "0.40"))

# Summary generation budget. ``SUMMARY_MAX_TOKENS`` caps the summarizer's
# output; ``SUMMARY_TIMEOUT_SECONDS`` is the hard timeout per summary call.
HISTORY_SUMMARY_MAX_TOKENS = int(os.getenv("HISTORY_SUMMARY_MAX_TOKENS", "10000"))
HISTORY_SUMMARY_TIMEOUT_SECONDS = float(os.getenv("HISTORY_SUMMARY_TIMEOUT_SECONDS", "30"))

# Active goal reminders are prompt-only steering. Values <= 0 disable the
# cadence without changing durable goal state.
GOAL_REMINDER_USER_TURN_INTERVAL = int(os.getenv("GOAL_REMINDER_USER_TURN_INTERVAL", "10"))

# ============ RETRIEVAL DEFAULTS ============
DEFAULT_RETRIEVAL_TOP_K = 10
DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD = 0.1
DEFAULT_RETRIEVAL_SEARCH_TYPE = "hybrid"

# Caption-first retrieval: when a chat turn carries image attachments, the KB
# search query text is enriched with a short vision-model caption of each image
# (instead of dropping the image). These bound the per-turn captioning cost.
RETRIEVAL_QUERY_CAPTION_MAX_IMAGES = int(os.getenv("RETRIEVAL_QUERY_CAPTION_MAX_IMAGES", "4"))
RETRIEVAL_QUERY_CAPTION_MAX_CHARS = int(os.getenv("RETRIEVAL_QUERY_CAPTION_MAX_CHARS", "600"))

# ============ RECOMMENDER DEFAULTS ============
DEFAULT_RECOMMENDER_SYSTEM_PROMPT = (
    "You are an impartial evaluator. Select the candidate that best satisfies the user's request. "
    "Use your judgment from the provided comparison context and prioritize substantive answer quality. "
    'Output strictly in JSON with the following schema: {"index": number, "reason": string}. '
    "The index must be the zero-based index of the best candidate."
)

# ============ AGENT NAMES ============
MAIN_AGENT_NAME = "MainAgent"

# Auth0 custom-claim namespace + key. Override via env vars when AgentFlow
# is deployed with a different Auth0 configuration.
AUTH0_CLAIM_NAMESPACE = os.getenv("AUTH0_CLAIM_NAMESPACE", "https://useagentflow.co/")
AUTH0_CLAIM_KEY = os.getenv("AUTH0_CLAIM_KEY", "agentflow")
if not AUTH0_CLAIM_NAMESPACE.strip():
    raise RuntimeError(
        "AUTH0_CLAIM_NAMESPACE must be a non-empty URL-like prefix. "
        "An empty namespace would prevent custom claim parsing and 403 every "
        "authenticated request downstream."
    )
if not AUTH0_CLAIM_KEY.strip():
    raise RuntimeError("AUTH0_CLAIM_KEY must be a non-empty claim key.")


# ============ CONTENT PACKS ============
# Base content defines this installation's default agent behavior and loads
# before framework-shipped generic content. Loaded extension descriptors own
# additive content roots that load after the effective base.
def _env_path_list(name: str) -> list[str]:
    return [p.strip() for p in os.getenv(name, "").split(",") if p.strip()]


def _env_bool(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value: true/false, 1/0, yes/no, or on/off.")


def _runtime_scope_partitioning_activation() -> tuple[bool, bool]:
    enabled = _env_bool("RUNTIME_SCOPE_PARTITIONING_ENABLED", default=False)
    drain_confirmed = _env_bool("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", default=False)
    if enabled and not drain_confirmed:
        raise ValueError(
            "RUNTIME_SCOPE_PARTITIONING_ENABLED requires "
            "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED=true after the claim-aware rollout is drained"
        )
    return enabled, drain_confirmed


AGENTFLOW_BASE_CONTENT_PATHS: list[str] = _env_path_list("AGENTFLOW_BASE_CONTENT_PATHS")
AGENTFLOW_EXTENSION_MODULES: list[str] = _env_path_list("AGENTFLOW_EXTENSION_MODULES")
AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED = _env_bool("AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", default=True)
AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED = _env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True)
AGENTFLOW_ADMIN_AUTH_PROVIDER = os.getenv("AGENTFLOW_ADMIN_AUTH_PROVIDER", "default").strip() or "default"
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
RUNTIME_SCOPE_PARTITIONING_ENABLED, RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED = (
    _runtime_scope_partitioning_activation()
)
AGENTFLOW_STRICT_DISCOVERY = _env_bool("AGENTFLOW_STRICT_DISCOVERY", default=True)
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
KB_CREATION_OPERATIONS_ENABLED = _env_bool("KB_CREATION_OPERATIONS_ENABLED", default=False)
# Development-only deterministic sales dataset tools for data-bound view verification.
AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED = _env_bool("AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED", default=False)
AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS = _positive_int_env("AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS", "1800")
KB_CREATION_MAX_ACTIVE_PER_TENANT = int(os.getenv("KB_CREATION_MAX_ACTIVE_PER_TENANT", "10"))
KB_CREATION_RETENTION_DAYS = _positive_int_env("KB_CREATION_RETENTION_DAYS", "7")
KB_CREATION_STORAGE_RETENTION_GRACE_DAYS = 2
KB_CREATION_STALE_SECONDS = int(os.getenv("KB_CREATION_STALE_SECONDS", "900"))
KB_CREATION_CLEANUP_MAX_RETRIES = int(os.getenv("KB_CREATION_CLEANUP_MAX_RETRIES", "8"))


logger = get_logger()


# ============ SETTINGS ============
class Settings(BaseSettings):
    """Environment-based settings that can override defaults."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # API Keys
    OPENAI_API_KEY: str | None = None
    OPENROUTER_API_KEY: str | None = None
    OPENROUTER_API_BASE: str | None = None
    OR_SITE_URL: str | None = None
    OR_APP_NAME: str | None = None
    OPENWEATHER_API_KEY: str | None = None

    # Auth0 Configuration (for multi-tenant settings)
    AUTH0_DOMAIN: str | None = None
    AUTH0_AUDIENCE: str | None = None
    AUTH0_ISSUER: str | None = None
    AUTH0_ALGORITHMS: Annotated[list[str], NoDecode] = ["RS256"]
    AUTH0_M2M_AUDIENCE: str | None = None
    AUTH0_M2M_ISSUER: str | None = None
    AUTH0_USER_TRUSTED_ISSUER_AUDIENCES: str | None = None
    AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES: str | None = None
    AUTH0_M2M_REQUIRED_SCOPE: str | None = None
    AUTH0_M2M_DELEGATION_REQUIRED_SCOPE: str = "agentflow:delegate"
    AUTH_SERVICE_ISSUER: str | None = None
    AUTH_SERVICE_AUDIENCE: str | None = None
    AUTH_SERVICE_JWKS_URL: str | None = None
    AUTH_SERVICE_ALGORITHMS: Annotated[list[str], NoDecode] = ["RS256"]
    AGENTFLOW_RUNTIME_SESSION_SECRET: str | None = None
    AGENTFLOW_RUNTIME_SESSION_ISSUER: str | None = None
    AGENTFLOW_RUNTIME_SESSION_AUDIENCE: str | None = None
    AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS: int = 3600
    AGENTFLOW_RUNTIME_SESSION_SCOPES: str | None = None
    HISTORY_REPLAY_ENRICHMENT_TTL_USER_TURNS: int = 3
    AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES: Annotated[int, Field(gt=0, le=256 * 1024 * 1024)] = 64 * 1024 * 1024

    # Dev Mode - ONLY enable in development/testing, never in production
    # When enabled, auth is bypassed and a mock dev user is used
    DEV_AUTH_BYPASS: bool = False
    LOCAL_DEVELOPMENT: bool = False

    # Environment (dev, staging, prod) - used for S3 bucket naming
    ENVIRONMENT: str = "dev"

    # CORS — extra explicit origins (comma-separated). "*" permits all (dev only).
    # Deployment domain patterns are configured in app/asgi.py; this is only for
    # additional exact-origin overrides.
    CORS_ALLOWED_ORIGINS: str = ""

    # Logging
    LOG_LEVEL: str = "INFO"

    # Datadog
    DATADOG_API_KEY: str | None = None
    DD_TRACE_ENABLED: bool = False
    DD_SERVICE: str = "agentflow"
    DD_ENV: str = "dev"
    DD_AGENT_HOST: str = "localhost"
    DD_DOGSTATSD_PORT: int = 8125
    DD_LLMOBS_ENABLED: bool = False
    DD_LLMOBS_ML_APP: str | None = None
    DD_LLMOBS_CAPTURE_CONTENT: bool = False

    # NewsAPI
    NEWSAPI_API_KEY: str | None = None

    # Slack Agent OAuth / Events API. Tenant Slack app credentials are stored
    # encrypted per binding in slack_bots; SLACK_SIGNING_SECRET is only for the
    # legacy shared callback route.
    SLACK_SIGNING_SECRET: str | None = None
    SLACK_REDIRECT_URI: str | None = None
    SLACK_USER_LINK_REDIRECT_URIS: str | None = None
    SLACK_EVENT_TENANTS: str | None = None
    SLACK_EVENT_MAX_AGE_SECONDS: int = 300
    SLACK_SOCKET_MODE_CONCURRENCY: int = 8
    SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS: int = 30
    SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS: int = 60
    SLACK_BROAD_MENTION_POLICY: str = "block"
    SLACK_BOT_SCOPES: str = (
        "app_mentions:read,assistant:write,channels:history,channels:read,chat:write,files:read,"
        "groups:history,groups:read,im:history,im:read,im:write,mpim:history,mpim:read,"
        "usergroups:read,users:read,users:read.email"
    )
    SLACK_USER_SCOPES: str | None = None

    # MCP OAuth — exact-origin allowlist for interactive authorization redirect
    # URIs (comma-separated, e.g. "https://app.example.com,https://admin.example.com").
    # The MCP OAuth start endpoint rejects any redirect_uri whose origin is not
    # an exact member of this list. Empty (the default) disables the flow and the
    # start endpoint returns 422 telling the operator to configure it.
    MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS: str = ""
    MCP_OAUTH_PUBLIC_CALLBACK_URL: str = ""

    # Detached chat runs keep executing after the browser's SSE connection
    # closes so the answer persists for reconnect via the recovery stream.
    # While detached (no SSE subscriber: neither the originating relay nor a
    # recovery-stream reconnect), the run is cancelled only if it makes no
    # progress — emits no new event — for this many continuous seconds. A
    # detached run that keeps emitting survives indefinitely: this is an
    # inactivity timeout for abandoned runs, NOT a duration cap, so long
    # autonomous jobs are not killed merely for being long while the user is
    # away. Any (re)attach disarms the inactivity timer.
    DETACHED_RUN_IDLE_CANCEL_SECONDS: float = 120

    # Conservative wall-clock safety net against an abandoned-but-still-
    # emitting runaway detached run (e.g. an infinite tool loop that keeps
    # producing events so the inactivity timer above never trips). This is
    # NOT a normal-operation limit — the default is deliberately generous
    # (6h). Independent of subscriber state and of the inactivity timer:
    # even an actively-emitting detached run is cancelled once wall-clock
    # since run start exceeds this ceiling.
    DETACHED_RUN_HARD_CEILING_SECONDS: float = 21600

    # These use the constants as defaults but can be overridden by env vars
    # For LLM configs, individual components are defined above and used to build the dicts.
    MAIN_AGENT_NAME: str = MAIN_AGENT_NAME

    @field_validator("AUTH0_ALGORITHMS", mode="before")
    @classmethod
    def _parse_auth0_algorithms(cls, value: Any) -> list[str]:
        """Allow AUTH0_ALGORITHMS as JSON array, bracketed list, or comma-separated string."""
        if value is None or value == "":
            return ["RS256"]
        if isinstance(value, list):
            parsed = [str(item).strip() for item in value if str(item).strip()]
            if parsed:
                return parsed
            raise ValueError("AUTH0_ALGORITHMS list cannot be empty")
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return ["RS256"]

            # Accept values like: ['RS256'] or ["RS256"] or [RS256]
            if raw.startswith("[") and raw.endswith("]"):
                inner = raw[1:-1].strip()
                if not inner:
                    raise ValueError("AUTH0_ALGORITHMS list cannot be empty")
                parts = [part.strip().strip("'\"") for part in inner.split(",")]
                parsed = [part for part in parts if part]
                if parsed:
                    return parsed
                raise ValueError("AUTH0_ALGORITHMS list cannot be empty")

            # Accept comma-separated values like: RS256,HS256
            parts = [part.strip().strip("'\"") for part in raw.split(",")]
            parsed = [part for part in parts if part]
            if parsed:
                return parsed
            raise ValueError("AUTH0_ALGORITHMS value is invalid")

        raise ValueError("AUTH0_ALGORITHMS must be a list or string")

    @field_validator("HISTORY_REPLAY_ENRICHMENT_TTL_USER_TURNS")
    @classmethod
    def _validate_history_replay_enrichment_ttl(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("HISTORY_REPLAY_ENRICHMENT_TTL_USER_TURNS must be greater than zero")
        return value


LOCAL_DEVELOPMENT_ENVIRONMENTS = {"dev", "development", "test", "testing", "local"}
NON_PRODUCTION_ENVIRONMENTS = {*LOCAL_DEVELOPMENT_ENVIRONMENTS, "dev-next"}
PRODUCTION_LIKE_ENVIRONMENTS = {"prod", "production", "prod-next", "stage", "staging"}


def local_development_features_enabled() -> bool:
    """Return true only when local-only convenience features may be enabled."""
    return bool(settings.LOCAL_DEVELOPMENT) or settings.ENVIRONMENT.strip().lower() in LOCAL_DEVELOPMENT_ENVIRONMENTS


def production_like_environment() -> bool:
    """Return true for environments that must fail closed for security controls."""
    return settings.ENVIRONMENT.strip().lower() in PRODUCTION_LIKE_ENVIRONMENTS


# Create settings instance. Non-production keeps the best-effort fallback so
# local tooling can still import the app while a developer repairs env vars.
# Production must fail loudly instead of booting with partial defaults.
try:
    settings = Settings()  # type: ignore
    logger.info("Settings loaded successfully")
except (ValueError, TypeError, OSError) as e:
    logger.critical(f"Failed to load settings: {e}")
    raw_environment = os.getenv("ENVIRONMENT", "dev").lower()
    if raw_environment not in NON_PRODUCTION_ENVIRONMENTS:
        raise
    settings = Settings.model_construct()  # type: ignore

# Guard: DEV_AUTH_BYPASS must never be enabled in production
if settings.DEV_AUTH_BYPASS and not local_development_features_enabled():
    raise RuntimeError(
        f"DEV_AUTH_BYPASS=true is not allowed in ENVIRONMENT={settings.ENVIRONMENT!r}. "
        "This setting bypasses authentication and must only be used in dev/test environments."
    )


def _validate_production_security_config() -> None:
    if not production_like_environment():
        return
    if settings.DEV_AUTH_BYPASS:
        raise RuntimeError("DEV_AUTH_BYPASS=true is not allowed in production-like environments")
    if AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED:
        raise RuntimeError(
            "AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED=true is not allowed in production-like environments"
        )
    required: dict[str, object] = {"ENCRYPTION_KEY": os.getenv("ENCRYPTION_KEY")}
    if AGENTFLOW_ADMIN_AUTH_PROVIDER in ("default", "noop"):
        required["AUTH0_USER_TRUSTED_ISSUER_AUDIENCES"] = settings.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES
    if AGENTFLOW_LEGACY_M2M_AUTH_ENABLED:
        required["AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES"] = settings.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "Production-like environments require security configuration for: " + ", ".join(sorted(missing))
        )


_validate_production_security_config()

# Export what's needed
__all__ = [
    # LLM config dataclass
    "LLMConfig",
    # Concurrency defaults
    "DEFAULT_CONCURRENCY_LIMIT",
    "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT",
    "AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS",
    "TOOL_THREADPOOL_MAX_WORKERS",
    "SANDBOX_TOOL_THREADPOOL_MAX_WORKERS",
    "DEFAULT_LLM_CONCURRENCY_LIMIT",
    "DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY",
    "LLM_RATE_LIMIT_RPM_PER_TENANT",
    "LLM_RATE_LIMIT_RPM_PER_USER",
    "LLM_BUDGET_RESERVATION_USD",
    "USAGE_METRICS_DEADLINE_SECONDS",
    "USAGE_METRICS_SHARED_GATE",
    "LLM_BUDGET_PER_USER_ENABLED_DEFAULT",
    "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED",
    "AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS",
    "AGENTFLOW_BUDGET_GRANT_RETENTION_DAYS",
    "AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS",
    "AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS",
    "AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS",
    "AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS",
    "AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS",
    # Core LLM defaults
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_AGENT_LLM_MODEL",
    "DEFAULT_AGENT_LLM_TEMPERATURE",
    "DEFAULT_AGENT_MAX_TOKENS",
    # Capability configurations
    "DEFAULT_REFLECTION_LLM_CONFIG",
    "DEFAULT_REFLECTION_LLM_MODEL",
    "DEFAULT_ENABLE_REFLECTION",
    "DEFAULT_MAX_REFLECTION_ATTEMPTS",
    "REFLECTION_CRITERIA_MAX_CHARS",
    "REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_MAX_TURNS",
    "TURN_BUDGET_WARNING_REMAINING_TURNS",
    # Conversation history management
    "HISTORY_COMPACTION_THRESHOLD_PCT",
    "HISTORY_KEEP_MESSAGES",
    "HISTORY_RECENT_TAIL_PCT",
    "HISTORY_SUMMARY_MAX_TOKENS",
    "HISTORY_SUMMARY_TIMEOUT_SECONDS",
    # Title generation
    "DEFAULT_TITLE_LLM_MODEL",
    "DEFAULT_TITLE_LLM_TEMPERATURE",
    "DEFAULT_TITLE_MAX_TOKENS",
    "DEFAULT_GOAL_JUDGE_LLM_MODEL",
    "DEFAULT_GOAL_JUDGE_LLM_TEMPERATURE",
    "DEFAULT_GOAL_JUDGE_MAX_TOKENS",
    # Retrieval configuration
    "DEFAULT_RETRIEVAL_TOP_K",
    "DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD",
    "DEFAULT_RETRIEVAL_SEARCH_TYPE",
    "RETRIEVAL_QUERY_CAPTION_MAX_IMAGES",
    "RETRIEVAL_QUERY_CAPTION_MAX_CHARS",
    # Transcript summary defaults
    "DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL",
    "DEFAULT_TRANSCRIPT_SUMMARY_LLM_TEMPERATURE",
    "DEFAULT_TRANSCRIPT_SUMMARY_MAX_TOKENS",
    # Query processor defaults
    "DEFAULT_QUERY_PROCESSOR_LLM_MODEL",
    "DEFAULT_QUERY_PROCESSOR_LLM_TEMPERATURE",
    "DEFAULT_QUERY_PROCESSOR_MAX_TOKENS",
    # Guardrail defaults
    "DEFAULT_GUARDRAIL_LLM_MODEL",
    "DEFAULT_GUARDRAIL_LLM_TEMPERATURE",
    "DEFAULT_GUARDRAIL_MAX_TOKENS",
    "DEFAULT_GUARDRAIL_REQUEST_TIMEOUT",
    "DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT",
    "GOAL_FEATURE_TENANT_ALLOWLIST",
    "GOAL_ATTENTION_NUDGE_AFTER_SECONDS",
    "GOAL_ATTENTION_REMINDER_AFTER_SECONDS",
    "GOAL_BACKGROUND_RUN_CONFLICT_MAX_ATTEMPTS",
    "GOAL_BACKGROUND_JOB_MAX_ATTEMPTS",
    "GOAL_JUDGE_MODE",
    "GOAL_JUDGE_SAMPLE_RATE",
    "GOAL_CONTINUATION_RECONCILE_LIMIT",
    "GOAL_CONTINUATION_STALE_AFTER_SECONDS",
    "GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS",
    "GOAL_MAX_BACKGROUND_TURNS_PER_DAY",
    "GOAL_MAX_BACKGROUND_TURNS_TOTAL",
    "GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS",
    "GOAL_UNDECLARED_TURN_DEFAULT_WAIT_SECONDS",
    # Timeout and retry configurations
    "DEFAULT_EXECUTABLE_TIMEOUT",
    "DEFAULT_TOOL_TIMEOUT",
    "DEFAULT_LLM_TIMEOUT",
    "DEFAULT_TOOL_MAX_RETRIES",
    "DEFAULT_TOOL_RETRY_DELAY",
    "DEFAULT_TOOL_BACKOFF_FACTOR",
    # Tool LLM defaults
    "DEFAULT_TOOL_LLM_MODEL",
    "DEFAULT_TOOL_LLM_TEMPERATURE",
    "DEFAULT_TOOL_MAX_TOKENS",
    "DEFAULT_TOOL_LLM_CONFIG",
    # Enrichment defaults
    "DEFAULT_ENRICHMENT_LLM_MODEL",
    "DEFAULT_ENRICHMENT_LLM_TEMPERATURE",
    "DEFAULT_ENRICHMENT_MAX_TOKENS",
    # Content packs
    "AGENTFLOW_BASE_CONTENT_PATHS",
    "AGENTFLOW_EXTENSION_MODULES",
    "AGENTFLOW_RUNTIME_DIR",
    "AGENTFLOW_CONTROL_DATABASE_URL",
    "AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS",
    "MODEL_CATALOG_SNAPSHOT_PATH",
    "MODEL_CATALOG_SNAPSHOT_WRITE_SCHEMA_VERSION",
    "MODEL_CATALOG_LITELLM_PROJECTION_ENABLED",
    "AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED",
    "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED",
    "AGENTFLOW_ADMIN_AUTH_PROVIDER",
    "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED",
    "AGENTFLOW_RUNTIME_AUTH_PROVIDER",
    "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER",
    "AGENTFLOW_SCOPE_RESOLVER_PROVIDER",
    "AGENTFLOW_TENANT_MAPPING_PROVIDER",
    "RUNTIME_SCOPE_PARTITIONING_ENABLED",
    "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED",
    "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE",
    "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT",
    "AGENTFLOW_STRICT_DISCOVERY",
    "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED",
    "AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED",
    "AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL",
    "KB_CREATION_OPERATIONS_ENABLED",
    "AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED",
    "AGENTFLOW_DATA_VIEW_FIXTURE_TTL_SECONDS",
    "KB_CREATION_MAX_ACTIVE_PER_TENANT",
    "KB_CREATION_RETENTION_DAYS",
    "KB_CREATION_STORAGE_RETENTION_GRACE_DAYS",
    "KB_CREATION_STALE_SECONDS",
    "KB_CREATION_CLEANUP_MAX_RETRIES",
    # Main agent name
    "MAIN_AGENT_NAME",
    "LOCAL_DEVELOPMENT_ENVIRONMENTS",
    # Settings instance
    "local_development_features_enabled",
    "production_like_environment",
    "settings",
]
