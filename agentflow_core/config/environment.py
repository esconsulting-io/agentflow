"""The one place outside ``config/`` settings that reads the process environment (rulebook CFG-1).

Every environment variable Core reads directly is declared here once, with a description, as an ``EnvVar``. Values
are read at call time, exactly like ``os.environ.get``, so tests that set variables with ``monkeypatch.setenv`` keep
working and no value is frozen at import. Parsing and defaults stay at the call site that owns the meaning.

Two reads are deliberately generic:

- ``read_env(name)`` for names chosen by data, such as a connection-provider manifest's declared settings.
- ``process_environment()`` for code that forwards or fingerprints the whole environment (subprocesses, digests).

Prefer a typed ``Settings`` field (``config/settings.py``) for new configuration that may be read once at startup.
This module is a leaf: it imports only the standard library.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from typing import overload


@dataclass(frozen=True)
class EnvVar:
    name: str
    description: str

    @overload
    def get(self) -> str | None: ...
    @overload
    def get(self, default: str) -> str: ...
    @overload
    def get(self, default: str | None) -> str | None: ...
    def get(self, default: str | None = None) -> str | None:
        """``os.environ.get(name, default)`` at call time."""
        return os.environ.get(self.name, default)

    def require(self) -> str:
        """``os.environ[name]``: raises ``KeyError`` when unset."""
        return os.environ[self.name]


@overload
def read_env(name: str) -> str | None: ...
@overload
def read_env(name: str, default: str) -> str: ...
def read_env(name: str, default: str | None = None) -> str | None:
    """Read a variable whose name comes from data (a manifest or settings entry), not from code."""
    return os.environ.get(name, default)


def process_environment() -> Mapping[str, str]:
    """The live process environment, for forwarding to subprocesses or fingerprinting. Do not mutate it."""
    return os.environ


# --------------------------------------------------------------------------------------- tenancy and database

TENANT = EnvVar("TENANT", "Single tenant database a standalone process serves.")
TENANT_NAMES = EnvVar("TENANT_NAMES", "Comma- or space-separated tenant databases served by this deployment.")
AGENTFLOW_TENANT_DISCOVERY_PROVIDER = EnvVar(
    "AGENTFLOW_TENANT_DISCOVERY_PROVIDER",
    "Optional installation-owned module:function returning the active tenant roster for migrations and workers.",
)
TENANT_DATABASES = EnvVar("TENANT_DATABASES", "Explicit tenant database list (alternative to TENANT_NAMES).")
PREWARM_TENANTS = EnvVar("PREWARM_TENANTS", "Tenants whose database pools are opened at startup.")
DATABASE_URL = EnvVar("DATABASE_URL", "PostgreSQL URL; its database is replaced per tenant.")
AURORA_ENDPOINT = EnvVar("AURORA_ENDPOINT", "Aurora host; with AURORA_USERNAME/PASSWORD it overrides DATABASE_URL.")
AURORA_USERNAME = EnvVar("AURORA_USERNAME", "Aurora user name.")
AURORA_PASSWORD = EnvVar("AURORA_PASSWORD", "Aurora password.")
AURORA_PORT = EnvVar("AURORA_PORT", "Aurora port (default 5432).")
DB_HEALTHCHECK_DATABASE = EnvVar("DB_HEALTHCHECK_DATABASE", "Database the readiness probe connects to.")
POSTGRES_ADMIN_DB = EnvVar("POSTGRES_ADMIN_DB", "Maintenance database used to create tenant databases.")

# ------------------------------------------------------------------------------------------------ observability

ENVIRONMENT = EnvVar("ENVIRONMENT", "Deployment environment name (also the Datadog env fallback).")
DD_ENV = EnvVar("DD_ENV", "Datadog environment tag.")
DD_SERVICE = EnvVar("DD_SERVICE", "Datadog service name.")
DD_SITE = EnvVar("DD_SITE", "Datadog intake site, e.g. datadoghq.com.")
DD_TRACE_ENABLED = EnvVar("DD_TRACE_ENABLED", "'true' enables APM tracing and DogStatsD metrics.")
DD_AGENT_HOST = EnvVar("DD_AGENT_HOST", "Datadog agent host for DogStatsD.")
DD_DOGSTATSD_PORT = EnvVar("DD_DOGSTATSD_PORT", "DogStatsD UDP port.")
DD_LLMOBS_ENABLED = EnvVar("DD_LLMOBS_ENABLED", "Truthy enables Datadog LLM Observability.")
DD_LLMOBS_ML_APP = EnvVar("DD_LLMOBS_ML_APP", "LLM Observability application name (lowercase).")
DATADOG_API_KEY = EnvVar("DATADOG_API_KEY", "API key for direct Datadog log shipping.")
AGENTFLOW_OBSERVABILITY_BACKEND = EnvVar(
    "AGENTFLOW_OBSERVABILITY_BACKEND",
    "Telemetry backend: datadog (default, needs the [datadog] extra), none, or a registered name.",
)
AGENTFLOW_METRICS_ENABLED = EnvVar("AGENTFLOW_METRICS_ENABLED", "'false' turns metrics off (default on).")
AGENTFLOW_TRACING_ENABLED = EnvVar("AGENTFLOW_TRACING_ENABLED", "'false' turns trace spans off (default on).")
AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED = EnvVar(
    "AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED", "'false' stops stamping trace ids onto log records (default on)."
)
AGENTFLOW_LLM_TRACING_ENABLED = EnvVar(
    "AGENTFLOW_LLM_TRACING_ENABLED", "'false' turns LLM-call spans off (default on)."
)

# ------------------------------------------------------------------------------------- local and eval identities

DEV_TENANT_NAME = EnvVar("DEV_TENANT_NAME", "Tenant of the DEV_AUTH_BYPASS principal.")
DEV_USER_EMAIL = EnvVar("DEV_USER_EMAIL", "Email of the DEV_AUTH_BYPASS principal.")
DEV_USER_NAME = EnvVar("DEV_USER_NAME", "Display name of the DEV_AUTH_BYPASS principal.")
EVAL_ACTOR_USER_ID = EnvVar("EVAL_ACTOR_USER_ID", "Subject eval runs act as.")
EVAL_ACTOR_NAME = EnvVar("EVAL_ACTOR_NAME", "Display name eval runs act as.")
EVAL_ACTOR_EMAIL = EnvVar("EVAL_ACTOR_EMAIL", "Email eval runs act as.")

# ------------------------------------------------------------------------------------------- secrets and storage

MCP_OAUTH_STATE_SIGNING_SECRET = EnvVar("MCP_OAUTH_STATE_SIGNING_SECRET", "Signs MCP OAuth state parameters.")
OPENAI_ADMIN_KEY = EnvVar("OPENAI_ADMIN_KEY", "OpenAI admin key for provider cost reconciliation.")
ANTHROPIC_ADMIN_KEY = EnvVar("ANTHROPIC_ADMIN_KEY", "Anthropic admin key for provider cost reconciliation.")
AWS_ACCESS_KEY_ID = EnvVar("AWS_ACCESS_KEY_ID", "Static AWS access key for S3 (credential chain when unset).")
AWS_SECRET_ACCESS_KEY = EnvVar("AWS_SECRET_ACCESS_KEY", "Static AWS secret key for S3.")
AWS_SESSION_TOKEN = EnvVar("AWS_SESSION_TOKEN", "AWS session token for S3.")
S3_ACCESS_KEY_ID = EnvVar(
    "S3_ACCESS_KEY_ID", "Access key for S3 only, used instead of AWS_ACCESS_KEY_ID when both S3 key settings are set."
)
S3_SECRET_ACCESS_KEY = EnvVar("S3_SECRET_ACCESS_KEY", "Secret key that goes with S3_ACCESS_KEY_ID.")
AWS_REGION = EnvVar("AWS_REGION", "AWS region for S3 (default us-east-1).")
S3_ENDPOINT_URL = EnvVar("S3_ENDPOINT_URL", "S3-compatible endpoint override (e.g. LocalStack, MinIO).")
AWS_ENDPOINT_URL_S3 = EnvVar("AWS_ENDPOINT_URL_S3", "AWS SDK-standard S3 endpoint override.")

# --------------------------------------------------------------------------------------------- model providers

ANTHROPIC_API_BASE = EnvVar("ANTHROPIC_API_BASE", "Anthropic API base URL override.")
XAI_API_BASE = EnvVar("XAI_API_BASE", "xAI API base URL override.")
OPENROUTER_API_BASE = EnvVar("OPENROUTER_API_BASE", "OpenRouter API base URL override.")
OR_SITE_URL = EnvVar("OR_SITE_URL", "HTTP-Referer sent to OpenRouter.")
OR_APP_NAME = EnvVar("OR_APP_NAME", "X-Title sent to OpenRouter.")

# ------------------------------------------------------------------------------------------- document parsing

TIKTOKEN_CACHE_DIR = EnvVar("TIKTOKEN_CACHE_DIR", "tiktoken encoding cache directory for parser workers.")
DATA_GYM_CACHE_DIR = EnvVar("DATA_GYM_CACHE_DIR", "Legacy tiktoken cache directory (fallback).")
AGENTFLOW_PRESENTATION_ENGINE = EnvVar("AGENTFLOW_PRESENTATION_ENGINE", "Installed OpenPresentation worker directory.")
DYLD_FALLBACK_LIBRARY_PATH = EnvVar(
    "DYLD_FALLBACK_LIBRARY_PATH", "macOS native library search path for parser workers."
)
