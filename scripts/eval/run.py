"""Replay eval scenarios through the agent HTTP API and measure latency/cost.

Hits the real chat endpoints so auth, tool credentials, context aggregation,
and persistence all behave identically to production:
- user / none mode: /api/v1/agent/{id}/chat
- m2m mode: /internal/evals/{id}/chat
- goal-mode tagged scenarios: /internal/evals/{id}/goal-turn

Usage:
    uv run python -m scripts.eval.run \
        --dataset core_workflows \
        --auth-mode m2m \
        --tag baseline \
        --output tmp/evals/results.tsv

    uv run python -m scripts.eval.run \
        --dataset meta_benchmark \
        --scenario-id eval_records_lookup \
        --tag smoke \
        --output tmp/evals/results_smoke.tsv

    uv run python -m scripts.eval.run \
        --dataset-file eval_datasets/local/demo_smoke.json \
        --skip-preflight \
        --output tmp/evals/demo_smoke.tsv

    uv run python -m scripts.eval.run \
        --dataset-file eval_datasets/local/demo_smoke.json \
        --scenario-id wiki_launch_checklist \
        --auth-mode dev-bypass \
        --output tmp/evals/demo_smoke-dev-bypass.tsv

    uv run python -m scripts.eval.run \
        --dataset-file eval_datasets/local/core.json \
        --eval-environment core \
        --concurrency 4 \
        --output tmp/evals/core.tsv
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Literal, cast
import uuid

from dotenv import load_dotenv
import httpx

from app.schemas.goals import GoalStartRequest
from app.schemas.internal_evals import EvalGoalTurnResponse
from framework.evals.dispatcher import get_eval_environment_initial_state_value
from scripts.eval.models import EvalDataset, EvalRunResult
from scripts.eval.utils import (
    _artifact_delta_score,
    _preferred_email_body,
    assess_cache_hydration,
    extract_artifact_marker_refs,
    extract_artifact_snapshot_from_events,
    list_remote_scenarios,
    load_eval_scenarios,
    load_local_eval_scenarios,
    run_log_key,
    strip_artifact_markers,
)

load_dotenv(override=True)

DEFAULT_BASE_URL = os.environ.get("AGENTFLOW_URL", "http://localhost:8000")
DEFAULT_AGENT_ID = os.environ.get("EVAL_AGENT_ID", "")
DEFAULT_AGENT_SELECTION = os.environ.get("EVAL_AGENT_SELECTION", "single")
DEFAULT_AGENT_SCOPE = os.environ.get("EVAL_AGENT_SCOPE", "roots")
DEFAULT_AUTH_MODE = os.environ.get("EVAL_AUTH_MODE", "auto")
DEFAULT_CONCURRENCY = int(os.environ.get("EVAL_CONCURRENCY", "1"))
DEFAULT_TURN_TIMEOUT_S = float(os.environ.get("EVAL_TURN_TIMEOUT_S", "600"))
DEFAULT_SERVER_WAIT_S = float(os.environ.get("EVAL_SERVER_WAIT_SECONDS", "120"))
SERVER_CHECK_INTERVAL_S = 2.0
DEFAULT_CLIENT_TIMEZONE = os.environ.get("EVAL_CLIENT_TIMEZONE", "UTC")
REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
SNC_TENANT_HEADER = "snc-tenant"
SNC_USERID_HEADER = "snc-userid"
EVAL_ENVIRONMENT_HEADER = "X-AgentFlow-Eval-Environment"
EVAL_GUARDRAILS_HEADER = "X-AgentFlow-Eval-Guardrails"
STATIC_AGENT_IDS_BY_NAME = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "RecordsAgent": "beab2b99-2910-41b1-ac20-d97128819c39",
    "EmailsAgent": "a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "TasksAgent": "962341f9-0471-476f-84dd-3e3bd3c32cb0",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
}

# ---------------------------------------------------------------------------
# Model + reasoning targets
# ---------------------------------------------------------------------------


def parse_model_target(value: str | None) -> tuple[str | None, str | None]:
    """Split ``provider/model@effort`` into a catalog id and reasoning effort."""
    if value is None:
        return None, None
    trimmed = value.strip()
    if not trimmed:
        return None, None
    if "@" not in trimmed:
        return trimmed, None
    catalog_id, _sep, effort = trimmed.rpartition("@")
    if catalog_id and "/" in catalog_id and effort in REASONING_EFFORTS:
        return catalog_id, effort
    return trimmed, None


def format_model_target(model: str, reasoning_effort: str | None) -> str:
    """Encode a catalog model and optional reasoning effort for storage/display."""
    catalog_id, _existing = parse_model_target(model)
    if catalog_id is None:
        catalog_id = model.strip()
    if not catalog_id or not reasoning_effort:
        return catalog_id
    return f"{catalog_id}@{reasoning_effort}"


def resolve_model_target(model: str | None, reasoning_effort: str | None) -> tuple[str | None, str | None]:
    """Return the catalog model id and reasoning effort from CLI flags.

    ``--model openai/gpt-5.4@high`` and ``--reasoning-effort high`` are equivalent.
    Conflicting values are rejected.
    """
    catalog_id, encoded_effort = parse_model_target(model)
    explicit = None
    if isinstance(reasoning_effort, str) and reasoning_effort.strip():
        explicit = reasoning_effort.strip()
    if explicit is not None and explicit not in REASONING_EFFORTS:
        supported = ", ".join(sorted(REASONING_EFFORTS))
        raise ValueError(f"reasoning_effort must be one of: {supported}")
    if encoded_effort and explicit and encoded_effort != explicit:
        raise ValueError(
            f"Conflicting reasoning effort: model target has '{encoded_effort}' but --reasoning-effort is '{explicit}'"
        )
    return catalog_id, explicit or encoded_effort


# ---------------------------------------------------------------------------
# Preflight checks
# ---------------------------------------------------------------------------

_PASS = "\033[32m[ok]\033[0m"
_FAIL = "\033[31m[FAIL]\033[0m"
_WARN = "\033[33m[WARN]\033[0m"


@dataclass(frozen=True)
class EvalRequestAuth:
    """Resolved auth configuration for eval HTTP calls."""

    mode: str
    token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    tenant: str | None = None
    user_id: str | None = None


@dataclass(frozen=True)
class AuthContext:
    """Concrete request configuration for replay and catalog requests."""

    mode: str
    endpoint_prefix: str = "/api/v1/agent"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentTarget:
    id: str
    name: str


def _first_non_empty(*values: str | None) -> str | None:
    """Return the first non-empty string from the provided values."""
    for value in values:
        if isinstance(value, str):
            normalized = value.strip()
            if normalized:
                return normalized
    return None


def _first_env(*keys: str) -> str | None:
    """Return the first non-empty environment variable value for the provided keys."""
    return _first_non_empty(*(os.getenv(key) for key in keys))


def _default_user_auth_token() -> str | None:
    """Return the default bearer token for user-auth eval runs."""
    return _first_env("EVAL_AUTH_TOKEN", "GRAPHQL_DEFAULT_BEARER_TOKEN", "BEARER_TOKEN")


def _default_m2m_token_url() -> str | None:
    """Derive the Auth0 client-credentials token URL from explicit config or issuer/domain."""
    explicit = _first_env("EVAL_M2M_TOKEN_URL", "AUTH0_M2M_TOKEN_URL")
    if explicit:
        return explicit

    issuer = _first_env("AUTH0_M2M_ISSUER", "AUTH0_ISSUER")
    if issuer:
        return issuer.rstrip("/") + "/oauth/token"

    domain = _first_env("AUTH0_DOMAIN")
    if domain:
        return f"https://{domain.rstrip('/')}/oauth/token"

    return None


def _normalize_auth0_domain(domain: str) -> str:
    stripped = domain.strip().rstrip("/")
    if not stripped:
        raise ValueError("Auth0 domain cannot be empty")
    if stripped.startswith("https://"):
        return stripped
    if stripped.startswith("http://"):
        return "https://" + stripped[len("http://") :]
    return f"https://{stripped}"


def _slugify(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "agent"


def _normalize_agent_ref(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _index_agents(agents: list[AgentTarget]) -> tuple[dict[str, AgentTarget], dict[str, AgentTarget]]:
    by_id: dict[str, AgentTarget] = {}
    by_name: dict[str, AgentTarget] = {}
    for agent in agents:
        by_id[agent.id] = agent
        by_name[agent.name.casefold()] = agent
    return by_id, by_name


def _m2m_config_from_args(args: argparse.Namespace) -> dict[str, str | None]:
    """Collect M2M auth config from CLI args with environment fallbacks."""
    return {
        "token": _first_non_empty(getattr(args, "auth_token", None), _first_env("EVAL_M2M_TOKEN", "EVAL_AUTH_TOKEN")),
        "token_url": _first_non_empty(getattr(args, "m2m_token_url", None), _default_m2m_token_url()),
        "domain": _first_non_empty(
            getattr(args, "m2m_auth0_domain", None),
            _first_env("AGENTFLOW_M2M_AUTH0_DOMAIN", "AUTH0_M2M_DOMAIN", "AUTH0_DOMAIN"),
        ),
        "client_id": _first_non_empty(
            getattr(args, "m2m_client_id", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_CLIENT_ID",
                "EVAL_M2M_CLIENT_ID",
                "AUTH0_M2M_CLIENT_ID",
                "AUTH0_CLIENT_ID",
            ),
        ),
        "client_secret": _first_non_empty(
            getattr(args, "m2m_client_secret", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
                "EVAL_M2M_CLIENT_SECRET",
                "AUTH0_M2M_CLIENT_SECRET",
                "AUTH0_CLIENT_SECRET",
            ),
        ),
        "audience": _first_non_empty(
            getattr(args, "m2m_audience", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_AUDIENCE",
                "EVAL_M2M_AUDIENCE",
                "AUTH0_M2M_AUDIENCE",
                "AUTH0_AUDIENCE",
            ),
        ),
        "scope": _first_non_empty(
            getattr(args, "m2m_scope", None),
            _first_env("EVAL_M2M_SCOPE", "AUTH0_M2M_REQUIRED_SCOPE"),
        ),
        "tenant": _first_non_empty(getattr(args, "m2m_tenant", None), _first_env("EVAL_M2M_TENANT")),
        "user_id": _first_non_empty(getattr(args, "m2m_user_id", None), _first_env("EVAL_M2M_USER_ID")),
        "tenant_param_name": _first_non_empty(
            getattr(args, "m2m_tenant_param_name", None),
            _first_env("AGENTFLOW_M2M_TENANT_PARAM_NAME", "EVAL_M2M_TENANT_PARAM_NAME"),
        )
        or "tenant",
    }


def _resolve_requested_auth_mode(args: argparse.Namespace, m2m_config: dict[str, str | None]) -> str:
    """Resolve the auth mode for eval replay, preferring M2M when fully configured."""
    requested_mode = (getattr(args, "auth_mode", DEFAULT_AUTH_MODE) or DEFAULT_AUTH_MODE).strip().lower()
    if requested_mode != "auto":
        return requested_mode

    has_m2m_identity = bool(m2m_config.get("tenant") and m2m_config.get("user_id"))
    has_m2m_token = bool(m2m_config.get("token"))
    has_domain_minting_config = all(m2m_config.get(key) for key in ("domain", "client_id", "client_secret", "audience"))
    has_token_url_minting_config = all(
        m2m_config.get(key) for key in ("token_url", "client_id", "client_secret", "audience")
    )
    if has_m2m_identity and (has_m2m_token or has_domain_minting_config or has_token_url_minting_config):
        return "m2m"

    if _first_non_empty(getattr(args, "auth_token", None), _default_user_auth_token()):
        return "user"

    return "none"


def _require_m2m_keys(
    m2m_config: dict[str, str | None],
    *,
    keys: tuple[str, ...],
    hint: str,
) -> None:
    """Raise a uniform error when required M2M config keys are unset."""
    missing = [key for key in keys if not m2m_config.get(key)]
    if missing:
        raise ValueError(f"M2M auth mode requires: {', '.join(missing)}. {hint}")


async def _mint_m2m_token(
    client: httpx.AsyncClient,
    *,
    token_url: str,
    client_id: str,
    client_secret: str,
    audience: str,
    scope: str | None = None,
    extra_payload: dict[str, str] | None = None,
    encoding: Literal["form", "json"] = "form",
    timeout: float = 30.0,
) -> str:
    """Exchange client credentials for an Auth0 machine token.

    `encoding="form"` is the OAuth2 RFC default and what Auth0 documents.
    `encoding="json"` exists for tenant-aware grants where the IdP-side
    rule expects a JSON body.

    `extra_payload` carries IdP-specific fields (e.g. Syncly's `tenant`
    parameter on the tenant-scoped Auth0 grant); they're merged into the
    request body next to the standard client-credentials fields.
    """
    payload: dict[str, str] = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "audience": audience,
    }
    if scope:
        payload["scope"] = scope
    if extra_payload:
        payload.update(extra_payload)

    try:
        if encoding == "json":
            resp = await client.post(token_url, json=payload, timeout=timeout)
        else:
            resp = await client.post(
                token_url,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=timeout,
            )
    except httpx.HTTPError as exc:
        raise ValueError(f"Failed to mint M2M token from {token_url}: {exc}") from exc

    if resp.status_code != 200:
        raise ValueError(f"Failed to mint M2M token from {token_url}: HTTP {resp.status_code} — {resp.text[:200]}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise ValueError(f"Auth0 token endpoint returned invalid JSON for {token_url}") from exc

    access_token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError(f"Auth0 token endpoint response missing access_token for {token_url}")
    return access_token.strip()


async def _resolve_eval_auth(client: httpx.AsyncClient, args: argparse.Namespace) -> EvalRequestAuth:
    """Resolve bearer token and headers for eval HTTP requests."""
    m2m_config = _m2m_config_from_args(args)
    mode = _resolve_requested_auth_mode(args, m2m_config)

    if mode == "dev-bypass":
        return EvalRequestAuth(mode="dev-bypass")

    if mode == "none":
        return EvalRequestAuth(mode="none")

    if mode == "user":
        auth_token = _first_non_empty(getattr(args, "auth_token", None), _default_user_auth_token())
        return EvalRequestAuth(mode="user", token=auth_token)

    if mode != "m2m":
        raise ValueError(f"Unsupported auth mode '{mode}'")

    _require_m2m_keys(
        m2m_config,
        keys=("tenant", "user_id"),
        hint="Set --m2m-tenant / --m2m-user-id or EVAL_M2M_TENANT / EVAL_M2M_USER_ID.",
    )
    tenant = cast(str, m2m_config["tenant"])
    user_id = cast(str, m2m_config["user_id"])
    scope = m2m_config.get("scope")

    provided_m2m_token = m2m_config.get("token")
    if provided_m2m_token:
        return EvalRequestAuth(
            mode="m2m",
            token=provided_m2m_token,
            headers={SNC_TENANT_HEADER: tenant, SNC_USERID_HEADER: user_id},
            tenant=tenant,
            user_id=user_id,
        )

    if m2m_config.get("domain"):
        _require_m2m_keys(
            m2m_config,
            keys=("client_id", "client_secret", "audience"),
            hint="Set the Auth0 client credentials or provide EVAL_M2M_TOKEN.",
        )
        token_url = f"{_normalize_auth0_domain(cast(str, m2m_config['domain']))}/oauth/token"
        extra_payload = {(m2m_config["tenant_param_name"] or "tenant"): tenant}
        encoding: Literal["form", "json"] = "json"
    else:
        _require_m2m_keys(
            m2m_config,
            keys=("token_url", "client_id", "client_secret", "audience"),
            hint=(
                "Set EVAL_M2M_TOKEN for a pre-minted machine token, or provide client-credentials "
                "config via EVAL_M2M_CLIENT_ID / EVAL_M2M_CLIENT_SECRET / EVAL_M2M_AUDIENCE."
            ),
        )
        token_url = cast(str, m2m_config["token_url"])
        extra_payload = None
        encoding = "form"

    token = await _mint_m2m_token(
        client,
        token_url=token_url,
        client_id=cast(str, m2m_config["client_id"]),
        client_secret=cast(str, m2m_config["client_secret"]),
        audience=cast(str, m2m_config["audience"]),
        scope=scope,
        extra_payload=extra_payload,
        encoding=encoding,
    )

    return EvalRequestAuth(
        mode="m2m",
        token=token,
        headers={SNC_TENANT_HEADER: tenant, SNC_USERID_HEADER: user_id},
        tenant=tenant,
        user_id=user_id,
    )


def _build_request_headers(auth: EvalRequestAuth, *, content_type: str | None = "application/json") -> dict[str, str]:
    """Build HTTP headers for eval requests to the local AgentFlow API."""
    headers: dict[str, str] = {}
    if content_type is not None:
        headers["Content-Type"] = content_type
    if auth.token:
        headers["Authorization"] = f"Bearer {auth.token}"
    headers.update(auth.headers)
    return headers


def _auth_context_from_eval_auth(auth: EvalRequestAuth) -> AuthContext:
    endpoint_prefix = "/internal/evals" if auth.mode in {"m2m", "dev-bypass"} else "/api/v1/agent"
    headers = _build_request_headers(auth, content_type=None)
    return AuthContext(
        mode=auth.mode,
        endpoint_prefix=endpoint_prefix,
        headers=headers,
    )


async def _build_auth_context(client: httpx.AsyncClient, args: argparse.Namespace) -> AuthContext:
    context = _auth_context_from_eval_auth(await _resolve_eval_auth(client, args))
    return _with_eval_environment(
        context,
        getattr(args, "eval_environment", None),
        allow_unauthenticated=getattr(args, "allow_unauthenticated_eval_environment", False),
    )


def _with_eval_environment(
    context: AuthContext,
    eval_environment: str | None,
    *,
    allow_unauthenticated: bool = False,
) -> AuthContext:
    if eval_environment is None:
        return context
    if context.mode == "none":
        if not allow_unauthenticated:
            raise ValueError(
                "--eval-environment with --auth-mode none requires the explicit "
                "--allow-unauthenticated-eval-environment opt-in and a server with DEV_AUTH_BYPASS enabled"
            )
        context = AuthContext(
            mode=context.mode,
            endpoint_prefix="/internal/evals",
            headers=context.headers,
        )
    elif context.mode != "m2m" or context.endpoint_prefix != "/internal/evals":
        raise ValueError(
            "--eval-environment requires scoped M2M auth, or --auth-mode none against a server "
            "with DEV_AUTH_BYPASS enabled"
        )
    from framework.evals.actor import eval_actor_request_headers

    return AuthContext(
        mode=context.mode,
        endpoint_prefix=context.endpoint_prefix,
        headers={
            **context.headers,
            EVAL_ENVIRONMENT_HEADER: eval_environment,
            **eval_actor_request_headers(auth_mode=context.mode),
        },
    )


def _extract_agents_from_payload(payload: object) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        agents = payload.get("agents", payload.get("data", []))
        if isinstance(agents, list):
            return [item for item in agents if isinstance(item, dict)]
    return []


async def _list_available_agents(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    include_subagents: bool = False,
) -> list[AgentTarget]:
    uses_internal_eval_endpoint = auth_context.endpoint_prefix == "/internal/evals"
    endpoint = "/internal/evals/agents" if uses_internal_eval_endpoint else "/api/v1/agents"
    if uses_internal_eval_endpoint and include_subagents:
        endpoint = f"{endpoint}?include_subagents=true"

    resp = await client.get(
        f"{base_url.rstrip('/')}{endpoint}",
        headers=auth_context.headers,
        timeout=30.0,
    )
    if resp.status_code != 200:
        raise ValueError(f"Failed to list agents via {endpoint}: HTTP {resp.status_code}")

    payload = resp.json()
    agents_payload = _extract_agents_from_payload(payload)
    targets: list[AgentTarget] = []
    seen: set[str] = set()
    for item in agents_payload:
        agent_id = str(item.get("id") or item.get("agent_id") or "").strip()
        agent_name = str(item.get("name") or item.get("label") or "").strip()
        if not agent_id or not agent_name or agent_id in seen:
            continue
        seen.add(agent_id)
        targets.append(AgentTarget(id=agent_id, name=agent_name))

    if not targets:
        raise ValueError(f"No agents available via {endpoint}")
    return targets


def _resolve_agent_target(
    reference: str,
    by_id: dict[str, AgentTarget],
    by_name: dict[str, AgentTarget],
) -> AgentTarget:
    normalized = reference.strip()
    if normalized in by_id:
        return by_id[normalized]
    by_name_hit = by_name.get(normalized.casefold())
    if by_name_hit:
        return by_name_hit

    sample_names = ", ".join(sorted(agent.name for agent in by_id.values())[:8])
    raise ValueError(f"Unknown agent reference '{reference}'. Available agents: {sample_names}")


def _resolve_dataset_turn_target(
    *,
    turn_agent_ref: str | None,
    dataset_agent_ref: str | None,
    root_target: AgentTarget,
    by_id: dict[str, AgentTarget],
    by_name: dict[str, AgentTarget],
) -> AgentTarget:
    turn_ref = _normalize_agent_ref(turn_agent_ref)
    if turn_ref:
        return _resolve_agent_target(turn_ref, by_id, by_name)

    dataset_ref = _normalize_agent_ref(dataset_agent_ref)
    if dataset_ref:
        return _resolve_agent_target(dataset_ref, by_id, by_name)

    return root_target


def _unique_agents(agents: list[AgentTarget]) -> list[AgentTarget]:
    unique: list[AgentTarget] = []
    seen: set[str] = set()
    for agent in agents:
        if agent.id in seen:
            continue
        seen.add(agent.id)
        unique.append(agent)
    return unique


async def _check_server(client: httpx.AsyncClient, base_url: str) -> bool:
    """Verify the agentflow server is reachable and healthy."""
    try:
        resp = await client.get(f"{base_url}/health", timeout=10.0)
        data = resp.json() if resp.status_code == 200 else {}
        status = data.get("status", "unknown")
        if resp.status_code == 200 and status in ("healthy", "degraded"):
            checks = data.get("checks", {})
            details = []
            for name, info in checks.items():
                state = info.get("status", "unknown") if isinstance(info, dict) else info
                if state != "healthy":
                    details.append(f"{name}={state}")
            suffix = f"  ({', '.join(details)})" if details else ""
            label = _PASS if status == "healthy" else _WARN
            print(f"  {label} Agentflow server: {status}{suffix}")
            return True
        print(f"  {_FAIL} Agentflow server: HTTP {resp.status_code} — {status}")
        return False
    except httpx.ConnectError:
        print(f"  {_FAIL} Agentflow server: connection refused at {base_url}")
        return False
    except httpx.TimeoutException:
        print(f"  {_FAIL} Agentflow server: health check timed out at {base_url}")
        return False
    except httpx.HTTPError as exc:
        print(f"  {_FAIL} Agentflow server: {exc}")
        return False
    except (OSError, ValueError) as exc:
        print(f"  {_FAIL} Agentflow server: {exc}")
        return False


async def _wait_for_server(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    timeout_s: float,
    print_lock: asyncio.Lock | None = None,
) -> bool:
    """Poll /health until the server recovers or timeout_s elapses."""
    deadline = time.monotonic() + max(timeout_s, 0.0)
    while time.monotonic() < deadline:
        if await _check_server(client, base_url):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_for = min(SERVER_CHECK_INTERVAL_S, remaining)
        if print_lock is not None:
            async with print_lock:
                print(f"  {_WARN} Waiting for AgentFlow at {base_url} ({remaining:.0f}s left)...")
        await asyncio.sleep(sleep_for)
    return False


async def _check_graphql(auth: EvalRequestAuth) -> bool:
    """Verify the GraphQL API is reachable and the bearer token is valid when required."""
    if auth.mode == "dev-bypass":
        print(f"  {_WARN} GraphQL API: not checked in local dev-bypass mode")
        return True
    if auth.mode == "m2m" and not os.getenv("INTERNAL_API_TOKEN"):
        print(f"  {_PASS} GraphQL API: skipped in m2m mode (server-side credentials expected)")
        return True

    gql_url = os.getenv("GRAPHQL_DEFAULT_URL") or os.getenv("TASKS_GRAPHQL_URL")
    if not gql_url:
        print(f"  {_FAIL} GraphQL API: GRAPHQL_DEFAULT_URL not set")
        return False

    headers = {"Content-Type": "application/json"}
    if auth.mode == "m2m":
        token = _first_env("INTERNAL_API_TOKEN")
        if not token:
            print(f"  {_FAIL} GraphQL API: INTERNAL_API_TOKEN not set for M2M/internal proxy auth")
            return False
        if not auth.tenant or not auth.user_id:
            print(f"  {_FAIL} GraphQL API: missing M2M tenant/user context")
            return False
        auth_scheme = os.getenv("GRAPHQL_AUTH_SCHEME", "Bearer").strip()
        headers["Authorization"] = f"{auth_scheme} {token}"
        headers[SNC_TENANT_HEADER] = auth.tenant
        headers[SNC_USERID_HEADER] = auth.user_id
    else:
        token = _first_env("GRAPHQL_DEFAULT_BEARER_TOKEN", "BEARER_TOKEN")
        if not token:
            print(f"  {_FAIL} GraphQL API: GRAPHQL_DEFAULT_BEARER_TOKEN not set")
            return False
        headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient() as gql_client:
        try:
            resp = await gql_client.post(
                gql_url,
                json={"query": "{ __typename }"},
                headers=headers,
                timeout=10.0,
            )
            data = resp.json()
            if resp.status_code == 200 and "data" in data:
                mode_label = "internal proxy auth" if auth.mode == "m2m" else "bearer token valid"
                print(f"  {_PASS} GraphQL API: reachable, {mode_label}")
                return True
            errors = data.get("errors", [])
            msg = errors[0].get("message", str(data)) if errors else str(data)
            if resp.status_code == 401 or "unauthorized" in msg.lower() or "jwt" in msg.lower():
                print(f"  {_FAIL} GraphQL API: token expired or invalid — {msg[:120]}")
            else:
                print(f"  {_FAIL} GraphQL API: HTTP {resp.status_code} — {msg[:120]}")
            return False
        except httpx.ConnectError:
            print(f"  {_FAIL} GraphQL API: connection refused at {gql_url}")
            return False
        except (OSError, ValueError) as exc:
            print(f"  {_FAIL} GraphQL API: {exc}")
            return False


async def _check_openai() -> bool:
    """Verify the OpenAI API key is set and valid."""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        print(f"  {_FAIL} OpenAI API: OPENAI_API_KEY not set")
        return False

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(
                "https://api.openai.com/v1/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=10.0,
            )
            if resp.status_code == 200:
                print(f"  {_PASS} OpenAI API: authenticated")
                return True
            print(f"  {_FAIL} OpenAI API: HTTP {resp.status_code} — key may be invalid")
            return False
        except (OSError, ValueError) as exc:
            print(f"  {_FAIL} OpenAI API: {exc}")
            return False


async def _check_perplexity() -> bool:
    """Verify the Perplexity API key is set (needed for research scenarios)."""
    key = os.getenv("PERPLEXITY_API_KEY")
    if not key:
        print(f"  {_WARN} Perplexity API: PERPLEXITY_API_KEY not set (research scenarios will fail)")
        return False
    print(f"  {_PASS} Perplexity API: key configured")
    return True


async def _check_model_access(
    client: httpx.AsyncClient,
    base_url: str,
    auth: EvalRequestAuth,
    model: str,
) -> bool:
    """Verify the configured provider credentials can reach ``model``."""
    print("\n--- Model access ---")
    headers = _build_request_headers(auth, content_type=None)
    headers["Accept"] = "application/json"
    try:
        resp = await client.get(
            f"{base_url.rstrip('/')}/api/v1/models",
            params={"scope": "tenant", "verify_access": "true"},
            headers=headers,
            timeout=20.0,
        )
        if resp.status_code != 200:
            print(f"  {_FAIL} Could not verify model access — HTTP {resp.status_code}")
            return False
        payload = resp.json()
        if not isinstance(payload, list):
            print(f"  {_FAIL} Could not verify model access — unexpected response")
            return False
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            if entry.get("id") != model:
                continue
            accessible = entry.get("providerAccessible")
            if accessible is False:
                reason = entry.get("providerAccessReason") or f"Provider credentials cannot access '{model}'"
                print(f"  {_FAIL} {reason}")
                return False
            print(f"  {_PASS} Model '{model}' is reachable")
            return True
        print(
            f"  {_FAIL} Model '{model}' is not enabled for this tenant. "
            "Pick a model from the Eval Runner list or enable it in AgentFlow settings."
        )
        return False
    except httpx.HTTPError as exc:
        print(f"  {_FAIL} Model access check failed: {exc}")
        return False


async def run_preflight(client: httpx.AsyncClient, base_url: str, auth: EvalRequestAuth) -> bool:
    """Run all preflight checks. Returns True if hard dependencies pass."""
    print("\n--- Preflight ---")

    server_ok, gql_ok, openai_ok = await asyncio.gather(
        _check_server(client, base_url),
        _check_graphql(auth),
        _check_openai(),
    )
    perplexity_ok = await _check_perplexity()

    all_hard = server_ok and gql_ok and openai_ok
    if not all_hard:
        print(f"\n  {_FAIL} Preflight failed — fix the errors above before running evals.")
    else:
        soft_warnings = "" if perplexity_ok else " (with warnings)"
        print(f"\n  {_PASS} Preflight passed{soft_warnings}")
    print()
    return all_hard


def _tsv_cell(value: str) -> str:
    """Make a string safe to embed in a single TSV field."""
    return value.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def _write_tsv_header(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(
            "eval_id\trun_index\tagent_id\tagent_name\tquality_score\tttft_ms\tlatency_ms\tcost_usd\tstatus\tdescription\t"
            "root_agent_name\tturn_target_agent_name\tsub_agents_invoked\ttasks_invoked\n"
        )


def _eval_run_id_for_item(item: _ReplayWorkItem) -> str:
    root_slug = _slugify(item.root_target.name)
    return f"{item.dataset.id}__root_{root_slug}"


def _completed_turn_counts(results_path: str) -> dict[str, int]:
    path = Path(results_path)
    if not path.is_file():
        return {}
    counts: dict[str, int] = {}
    with path.open("r", encoding="utf-8") as handle:
        header = handle.readline()
        if not header:
            return {}
        for line in handle:
            eval_id = line.split("\t", 1)[0].strip()
            if not eval_id:
                continue
            base_id = re.sub(r"_t\d+$", "", eval_id)
            counts[base_id] = counts.get(base_id, 0) + 1
    return counts


def _work_item_is_complete(item: _ReplayWorkItem, completed_turns: dict[str, int]) -> bool:
    eval_run_id = _eval_run_id_for_item(item)
    return completed_turns.get(eval_run_id, 0) >= len(item.dataset.turns)


def _prepare_output_files(
    *,
    results_path: str,
    run_log_path: str,
    trace_jsonl_path: str,
    resume: bool,
) -> None:
    if resume and Path(results_path).is_file() and Path(results_path).stat().st_size > 0:
        Path(run_log_path).touch(exist_ok=True)
        Path(trace_jsonl_path).touch(exist_ok=True)
        return
    _write_tsv_header(results_path)
    with open(run_log_path, "w", encoding="utf-8"):
        pass
    with open(trace_jsonl_path, "w", encoding="utf-8"):
        pass


def _append_tsv_row(path: str, result: EvalRunResult, description: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        ttft_ms = f"{result.ttft_ms:.0f}" if result.ttft_ms is not None else ""
        f.write(
            f"{result.eval_id}_t{result.turn_index}\t"
            f"{result.run_index}\t"
            f"{result.agent_id}\t"
            f"{_tsv_cell(result.agent_name or '')}\t"
            f"0.000\t"
            f"{ttft_ms}\t"
            f"{result.latency_ms:.0f}\t"
            f"{result.cost_usd:.6f}\t"
            f"{result.status}\t"
            f"{_tsv_cell(description)}\t"
            f"{_tsv_cell(result.root_agent_name or '')}\t"
            f"{_tsv_cell(result.turn_target_agent_name or '')}\t"
            f"{','.join(result.sub_agent_calls) or '-'}\t"
            f"{','.join(result.task_calls) or '-'}\n"
        )


def _append_run_log(path: str, result: EvalRunResult) -> None:
    block_id = run_log_key(f"{result.eval_id}_t{result.turn_index}", result.run_index)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"--- {block_id} ---\n")
        f.write(f"agent_id: {result.agent_id}\n")
        f.write(f"agent_name: {result.agent_name or ''}\n")
        f.write(f"model: {result.model}\n")
        f.write(f"tag: {result.tag}\n")
        f.write(f"user: {result.user_message}\n")
        f.write(f"ttft_ms: {result.ttft_ms if result.ttft_ms is not None else 'n/a'}\n")
        f.write(f"tools_called: {', '.join(result.tool_calls) or 'none'}\n")
        f.write(f"direct_tool_calls: {', '.join(result.direct_tool_calls) or 'none'}\n")
        f.write(f"sub_agent_calls: {', '.join(result.sub_agent_calls) or 'none'}\n")
        f.write(f"task_calls: {', '.join(result.task_calls) or 'none'}\n")
        f.write(f"root_agent_name: {result.root_agent_name or ''}\n")
        f.write(f"turn_target_agent_name: {result.turn_target_agent_name or ''}\n")
        f.write(f"response_length: {len(result.response)}\n")
        f.write(f"latency_ms: {result.latency_ms:.0f}\n")
        f.write(f"cost_usd: {result.cost_usd:.6f}\n")
        f.write(f"tokens_in: {result.tokens_in}\n")
        f.write(f"tokens_out: {result.tokens_out}\n")
        if result.error:
            f.write(f"error: {result.error}\n")
        f.write(f"response: {result.response}\n")
        f.write("---\n\n")


def _trace_path_for_results(results_path: str) -> str:
    """Return the structured trace sidecar path for a results file."""
    root, _extension = os.path.splitext(results_path)
    return f"{root}.traces.jsonl"


def _run_log_path_for_results(results_path: str) -> str:
    """Return the human-readable run log path for a results file."""
    root, _extension = os.path.splitext(results_path)
    return f"{root}.log"


def _trace_record(result: EvalRunResult) -> dict:
    """Build the complete, parseable trace persisted for one replayed turn."""
    record = {
        "scenario_id": result.eval_id,
        "turn_index": result.turn_index,
        "run_index": result.run_index,
        "conversation_id": result.conversation_id,
        "message_id": result.message_id,
        "agent_id": result.agent_id,
        "agent_name": result.agent_name,
        "root_agent_name": result.root_agent_name,
        "turn_target_agent_name": result.turn_target_agent_name,
        "user_input": result.user_message,
        "reference_response": result.reference_response,
        "reference_tool_calls": result.reference_tool_calls,
        "final_response": result.response,
        "error": result.error,
        "status": result.status,
        "tag": result.tag,
        "model": result.model,
        "metrics": {
            "ttft_ms": result.ttft_ms,
            "latency_ms": result.latency_ms,
            "cost_usd": result.cost_usd,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
        },
        "tool_calls": result.tool_calls,
        "direct_tool_calls": result.direct_tool_calls,
        "sub_agent_calls": result.sub_agent_calls,
        "task_calls": result.task_calls,
        "events": result.events,
        "cache_hydration": assess_cache_hydration(result.events),
    }
    if result.conversation_run_id:
        record["conversation_run_id"] = result.conversation_run_id
    if result.run_context is not None:
        record["run_context"] = result.run_context
    if result.goal_state is not None:
        record["goal_state"] = result.goal_state
        record["goal_continuations"] = result.goal_continuations
    return record


def _append_trace_jsonl(path: str, result: EvalRunResult) -> None:
    """Append one untruncated trace in this runner's single-writer output set.

    Concurrent runner processes must use distinct ``--output`` paths because
    the TSV, run log, and trace sidecar are initialized and written together.
    Write errors intentionally propagate so an eval cannot continue while
    silently producing an incomplete trace sidecar.
    """
    with open(path, "a", encoding="utf-8") as f:
        json.dump(_trace_record(result), f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def _enforce_conversation_continuity(result: EvalRunResult, *, has_followup_turn: bool) -> bool:
    """Fail a multi-turn sequence if the server did not return its conversation id."""
    if not has_followup_turn or result.conversation_id:
        return True
    if not result.error:
        result.error = "Server did not return a conversation_id required for the next turn"
    result.status = "crash"
    return False


def _artifact_content_is_usable(artifact_type: str, content: dict) -> bool:
    """Return True when fetched artifact content has enough fields to summarize."""
    if artifact_type == "draft_email":
        # A recipient or subject by itself is an in-flight fragment, not a
        # usable draft. In particular, treating ``to`` as usable causes the
        # preview fallback to invent ``Subject: Untitled email`` after a
        # failed stream. Keep body-only snapshots usable for diagnostics and
        # existing streamed-body scoring; metadata can be absent in a valid
        # partial snapshot while the body is still informative.
        return isinstance(content.get("body"), str) and bool(content["body"].strip())
    if artifact_type == "draft_task":
        return bool(content.get("title") or content.get("description"))
    if artifact_type == "draft_meeting_invite":
        return bool(content.get("title") or content.get("start_time"))
    return any(value not in (None, "", {}, []) for value in content.values())


def _merge_draft_email_content(
    *,
    fetched: dict | None,
    streamed: dict | None,
    preview: dict | None,
    fetched_state: dict | None = None,
    streamed_state: dict | None = None,
) -> dict | None:
    """Pick the richest draft_email snapshot available to eval scoring/judging."""
    scored: list[tuple[int, dict]] = []
    if isinstance(fetched, dict) and _artifact_content_is_usable("draft_email", fetched):
        scored.append((_artifact_delta_score(fetched, fetched_state or {}), fetched))
    if isinstance(streamed, dict) and _artifact_content_is_usable("draft_email", streamed):
        scored.append((_artifact_delta_score(streamed, streamed_state or {}), streamed))
    merged = dict(max(scored, key=lambda item: item[0])[1] if scored else {})
    preferred_body = _preferred_email_body(
        merged.get("body"),
        fetched.get("body") if isinstance(fetched, dict) else None,
        streamed.get("body") if isinstance(streamed, dict) else None,
        preview.get("body_preview") if isinstance(preview, dict) else None,
    )
    if preferred_body:
        merged["body"] = preferred_body
    if isinstance(preview, dict):
        preview_title = preview.get("title")
        if (
            not merged.get("subject")
            and isinstance(preview_title, str)
            and preview_title.strip()
            and preview_title.strip() != "Untitled email"
        ):
            merged["subject"] = preview_title.strip()
        preview_to = preview.get("to")
        if not merged.get("to") and isinstance(preview_to, str) and preview_to.strip() and preview_to != "?":
            merged["to"] = preview_to.strip()
        body_preview = preview.get("body_preview")
        if not merged.get("body") and isinstance(body_preview, str) and body_preview.strip():
            merged["body"] = body_preview.strip()
    return merged if _artifact_content_is_usable("draft_email", merged) else None


def _summarize_artifact_content(
    artifact_type: str,
    content: dict,
    *,
    preview: dict | None = None,
) -> str:
    """Build a human-readable summary from artifact content for eval scoring."""
    if artifact_type == "draft_email":
        if isinstance(preview, dict):
            body_preview = preview.get("body_preview")
            if not content.get("body") and isinstance(body_preview, str) and body_preview.strip():
                content = {**content, "body": body_preview.strip()}
        parts = []
        for key, label in (("to", "To"), ("cc", "Cc"), ("bcc", "Bcc"), ("subject", "Subject")):
            value = content.get(key)
            if isinstance(value, str) and value.strip() and value.strip() != "?":
                parts.append(f"{label}: {value.strip()}")
        if content.get("body"):
            parts.append("Body:")
            parts.append(str(content["body"]))
        return "[Email Draft]\n" + "\n".join(parts) if parts else "[Email Draft] (empty)"

    if artifact_type == "draft_task":
        parts = []
        if content.get("title"):
            parts.append(f"Title: {content['title']}")
        if content.get("description"):
            parts.append(f"Description: {content['description']}")
        if content.get("due_date"):
            parts.append(f"Due: {content['due_date']}")
        if content.get("assignee"):
            parts.append(f"Assignee: {content['assignee']}")
        return "[Task Draft]\n" + "\n".join(parts) if parts else "[Task Draft] (empty)"

    if artifact_type == "draft_meeting_invite":
        parts = []
        if content.get("title"):
            parts.append(f"Title: {content['title']}")
        if content.get("start_time"):
            parts.append(f"Start: {content['start_time']}")
        if content.get("duration_minutes"):
            parts.append(f"Duration: {content['duration_minutes']}min")
        if content.get("attendees"):
            parts.append(f"Attendees: {content['attendees']}")
        return "[Meeting Invite]\n" + "\n".join(parts) if parts else "[Meeting Invite] (empty)"

    summary_parts = [f"{k}: {v}" for k, v in content.items() if v and k not in ("id", "created_at", "updated_at")]
    return f"[{artifact_type}]\n" + "\n".join(summary_parts[:10]) if summary_parts else f"[{artifact_type}] (empty)"


def _artifact_stream_error_summary(artifact_type: str, state: dict) -> str:
    """Describe an incomplete or failed artifact stream for eval scoring."""
    failure_reason = state.get("failure_reason")
    stream_status = state.get("stream_status")
    if isinstance(failure_reason, str) and failure_reason.strip():
        return f"[{artifact_type}] (stream error: {failure_reason.strip()})"
    if isinstance(stream_status, str) and stream_status.strip():
        return f"[{artifact_type}] (stream status: {stream_status.strip()})"
    return f"[{artifact_type}] (stream incomplete)"


def _artifact_preview_summary(artifact_type: str, preview: dict) -> str | None:
    """Build a short summary from artifact preview metadata when content is empty."""
    if artifact_type == "draft_email":
        content = _merge_draft_email_content(fetched=None, streamed=None, preview=preview)
        if content is not None:
            return _summarize_artifact_content(artifact_type, content, preview=preview)
        # A preview title is not enough to represent a draft. Returning the
        # generic title here turns an invalid empty stream into a usable
        # looking "Untitled email" summary.
        return None
    title = preview.get("title")
    subtitle = preview.get("subtitle")
    parts: list[str] = []
    if isinstance(title, str) and title.strip():
        parts.append(title.strip())
    if isinstance(subtitle, str) and subtitle.strip():
        parts.append(subtitle.strip())
    if not parts:
        return None
    return f"[{artifact_type}]\n" + "\n".join(parts)


async def _fetch_artifact_summaries(
    client: httpx.AsyncClient,
    base_url: str,
    text: str,
    headers: dict[str, str],
    *,
    events: list[dict] | None = None,
) -> str:
    """Extract artifact IDs from response text, fetch their content, and return a readable summary."""
    artifact_refs = extract_artifact_marker_refs(text)
    if not artifact_refs:
        return text

    summaries: list[str] = []
    for artifact_type, artifact_id in artifact_refs:
        fetched_content: dict | None = None
        streamed_content: dict | None = None
        streamed_state: dict | None = None
        artifact_state: dict | None = None
        artifact_preview: dict | None = None
        fetch_failed = False
        try:
            resp = await client.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=headers, timeout=10.0)
            if resp.status_code == 200:
                payload = resp.json()
                fetched = payload.get("content", {})
                state = payload.get("state")
                preview = payload.get("preview")
                if isinstance(state, dict):
                    artifact_state = state
                if isinstance(preview, dict):
                    artifact_preview = preview
                if isinstance(fetched, dict) and _artifact_content_is_usable(artifact_type, fetched):
                    fetched_content = fetched
            else:
                fetch_failed = True
        except (httpx.HTTPError, KeyError, ValueError):
            fetch_failed = True

        if events:
            streamed = extract_artifact_snapshot_from_events(events, artifact_id)
            if isinstance(streamed, dict):
                candidate_content = streamed.get("content")
                streamed_state = streamed.get("state")
                streamed_preview = streamed.get("preview")
                if isinstance(candidate_content, dict) and _artifact_content_is_usable(
                    artifact_type, candidate_content
                ):
                    streamed_content = candidate_content
                if artifact_state is None and isinstance(streamed_state, dict):
                    artifact_state = streamed_state
                if artifact_preview is None and isinstance(streamed_preview, dict):
                    artifact_preview = streamed_preview

        if artifact_type == "draft_email":
            content = _merge_draft_email_content(
                fetched=fetched_content,
                streamed=streamed_content,
                preview=artifact_preview,
                fetched_state=artifact_state if fetched_content is not None else None,
                streamed_state=streamed_state if isinstance(streamed_state, dict) else None,
            )
        else:
            content = fetched_content or streamed_content

        if content is not None:
            summaries.append(_summarize_artifact_content(artifact_type, content, preview=artifact_preview))
        elif isinstance(artifact_state, dict) and artifact_state.get("stream_status") == "error":
            summaries.append(_artifact_stream_error_summary(artifact_type, artifact_state))
        elif artifact_preview is not None:
            preview_summary = _artifact_preview_summary(artifact_type, artifact_preview)
            summaries.append(preview_summary or _summarize_artifact_content(artifact_type, {}))
        elif fetch_failed:
            summaries.append(f"[{artifact_type}] (fetch failed)")
        else:
            summaries.append(_summarize_artifact_content(artifact_type, {}))

    prose = strip_artifact_markers(text)
    parts = [prose] if prose else []
    parts.extend(summaries)
    return "\n\n".join(parts) if parts else text


async def _replay_turn(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    agent_id: str,
    agent_name: str | None,
    root_agent_name: str | None,
    conversation_id: str | None,
    user_message: str,
    eval_id: str,
    turn_index: int,
    run_index: int,
    tag: str,
    model: str | None,
    temperature: float | None,
    client_timezone: str = DEFAULT_CLIENT_TIMEZONE,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    guardrails_enabled: bool = False,
    reasoning_effort: str | None = None,
) -> EvalRunResult:
    """POST to the real chat endpoint and parse the response."""
    message_id = f"eval_msg_{uuid.uuid4().hex[:12]}"
    replay_url = f"{base_url.rstrip('/')}{auth_context.endpoint_prefix}/{agent_id}/chat"

    body: dict = {
        "message": user_message,
        "message_id": message_id,
        "stream": True,
        "verbose": True,
    }
    normalized_timezone = client_timezone.strip() if isinstance(client_timezone, str) else ""
    if normalized_timezone:
        body["client_timezone"] = normalized_timezone
    if conversation_id:
        body["conversation_id"] = conversation_id
    if model:
        body["model"] = model
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    if temperature is not None:
        body["temperature"] = temperature

    headers: dict[str, str] = {"Content-Type": "application/json", **auth_context.headers}
    if EVAL_ENVIRONMENT_HEADER in headers:
        headers[EVAL_GUARDRAILS_HEADER] = "enabled" if guardrails_enabled else "disabled"

    start = time.perf_counter()
    response_text = ""
    tool_calls: list[str] = []
    direct_tool_calls: list[str] = []
    sub_agent_calls: list[str] = []
    task_calls: list[str] = []
    root_delta_chunks: list[str] = []
    ttft_ms: float | None = None
    tokens_in = 0
    tokens_out = 0
    total_cost = 0.0
    model_used = model or ""
    error_msg: str | None = None
    blocked = False
    events: list[dict] = []
    returned_conversation_id = conversation_id

    timeout_label = f"{timeout_s:g}s"
    try:
        async with asyncio.timeout(timeout_s):
            async with client.stream(
                "POST",
                replay_url,
                json=body,
                headers=headers,
                timeout=None,
            ) as resp:
                if resp.status_code != 200:
                    error_body = (await resp.aread()).decode("utf-8", errors="replace")
                    error_msg = f"HTTP {resp.status_code}: {error_body[:500]}"
                else:
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        try:
                            event = json.loads(line[6:])
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue

                        events.append(event)
                        etype = event.get("type", "")
                        parent = event.get("parent_call_id")
                        content = event.get("content")
                        is_root_event = parent is None
                        if is_root_event and etype in {"stream_accepted", "stream_run_started", "start"}:
                            event_conversation_id = event.get("conversation_id")
                            if not isinstance(event_conversation_id, str) and isinstance(content, dict):
                                event_conversation_id = content.get("conversation_id")
                            if isinstance(event_conversation_id, str) and event_conversation_id:
                                returned_conversation_id = event_conversation_id

                        if etype == "start" and parent:
                            name = ""
                            role = ""
                            if isinstance(content, dict):
                                name = content.get("name", "")
                                role = str(content.get("role", "")).strip().lower()
                            if name and role in {"sub_agent", "tool", "task"}:
                                tool_calls.append(name)
                                if role == "sub_agent":
                                    sub_agent_calls.append(name)
                                elif role == "tool":
                                    direct_tool_calls.append(name)
                                elif role == "task":
                                    task_calls.append(name)

                        elif etype == "delta" and not parent:
                            if isinstance(content, str) and content:
                                root_delta_chunks.append(content)
                                if ttft_ms is None and content.strip():
                                    ttft_ms = (time.perf_counter() - start) * 1000

                        elif etype == "end" and not parent:
                            content = content or {}
                            if isinstance(content, dict):
                                result = content.get("result", "")
                                if isinstance(result, dict) and result.get("terminal_outcome") == "blocked":
                                    blocked = True
                                elif isinstance(result, str) and result:
                                    response_text = result
                                tokens_in = content.get("input_tokens", 0) or 0
                                tokens_out = content.get("output_tokens", 0) or 0
                                total_cost = float(content.get("total_cost", 0) or 0)
                                models = content.get("models_used")
                                if isinstance(models, list) and models:
                                    model_used = models[0]

                        elif etype == "error" and not parent:
                            content = content or {}
                            if isinstance(content, dict):
                                error_msg = content.get("error_message", str(content))
                            else:
                                error_msg = str(content)
    except httpx.TimeoutException:
        error_msg = f"Request timed out ({timeout_label})"
    except httpx.HTTPError as exc:
        error_msg = f"HTTP stream error: {exc}"
    except TimeoutError:
        error_msg = f"Request timed out ({timeout_label})"
    except (OSError, ValueError, RuntimeError) as exc:
        error_msg = str(exc)

    if not response_text and root_delta_chunks:
        response_text = "".join(root_delta_chunks)

    if response_text and extract_artifact_marker_refs(response_text):
        import contextlib

        with contextlib.suppress(Exception):
            response_text = await _fetch_artifact_summaries(
                client,
                base_url,
                response_text,
                headers,
                events=events,
            )

    elapsed_ms = (time.perf_counter() - start) * 1000

    result = EvalRunResult(
        eval_id=eval_id,
        turn_index=turn_index,
        run_index=run_index,
        agent_id=agent_id,
        agent_name=agent_name,
        root_agent_name=root_agent_name,
        turn_target_agent_name=agent_name,
        user_message=user_message,
        response=response_text,
        # Preserve duplicate names so the judge can count repeated tool use (e.g. parallel create_tasks).
        tool_calls=tool_calls,
        direct_tool_calls=direct_tool_calls,
        sub_agent_calls=sub_agent_calls,
        task_calls=task_calls,
        ttft_ms=ttft_ms,
        latency_ms=elapsed_ms,
        cost_usd=total_cost,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=format_model_target(model_used, reasoning_effort) if reasoning_effort else model_used,
        tag=tag,
        status="blocked" if blocked else "crash" if (error_msg and not response_text) else tag,
        error="blocked" if blocked else error_msg,
        conversation_id=returned_conversation_id,
        message_id=message_id,
        events=events,
    )
    if auth_context.endpoint_prefix == "/internal/evals":
        await _enrich_result_run_context(client, base_url, auth_context, result)
    return result


async def _replay_unattended_goal_turn(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    agent_id: str,
    agent_name: str | None,
    root_agent_name: str | None,
    conversation_id: str | None,
    user_message: str,
    eval_id: str,
    scenario_id: str,
    turn_index: int,
    run_index: int,
    tag: str,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
) -> EvalRunResult:
    """POST one seeded goal turn to the production unattended driver."""
    started_at = time.perf_counter()
    error_msg: str | None = None
    goal_turn: EvalGoalTurnResponse | None = None
    eval_environment = auth_context.headers.get(EVAL_ENVIRONMENT_HEADER)
    if auth_context.endpoint_prefix != "/internal/evals" or eval_environment is None:
        error_msg = "Goal-mode eval scenarios require an eval-environment-backed internal eval context."
    else:
        try:
            goal_turns = get_eval_environment_initial_state_value(eval_environment, "goal_turns")
            if not isinstance(goal_turns, dict):
                raise ValueError(f"Eval environment {eval_environment!r} does not define goal_turns.")
            scenario_turns = goal_turns.get(scenario_id)
            if not isinstance(scenario_turns, list):
                raise ValueError(
                    f"Eval environment {eval_environment!r} has no goal turns for scenario {scenario_id!r}."
                )
            if turn_index >= len(scenario_turns) or not isinstance(scenario_turns[turn_index], dict):
                raise ValueError(
                    f"Eval environment {eval_environment!r} has no goal turn {turn_index} for scenario {scenario_id!r}."
                )
            payload = dict(scenario_turns[turn_index])
            headers = {"Content-Type": "application/json", **auth_context.headers}
            if payload.get("trigger") == "start":
                if conversation_id is not None:
                    raise ValueError("Goal start eval turns cannot reuse an existing conversation.")
                if set(payload) != {"trigger", "goal"}:
                    raise ValueError("Goal start eval turns require exactly trigger and goal.")
                goal_payload = payload["goal"]
                goal = GoalStartRequest.model_validate(goal_payload)
                create_response = await client.post(
                    f"{base_url.rstrip('/')}/api/v1/conversations",
                    json={
                        "agent_id": agent_id,
                        "title": goal.objective,
                        "origin_type": "system_chat",
                    },
                    headers=headers,
                    timeout=timeout_s,
                )
                if create_response.status_code != 200:
                    raise ValueError(
                        f"Conversation seed failed: HTTP {create_response.status_code}: {create_response.text[:500]}"
                    )
                created_conversation = create_response.json().get("conversation")
                if not isinstance(created_conversation, dict):
                    raise ValueError("Conversation seed response is missing conversation.")
                seeded_conversation_id = created_conversation.get("id")
                if not isinstance(seeded_conversation_id, str) or not seeded_conversation_id:
                    raise ValueError("Conversation seed response is missing conversation.id.")
                goal_response = await client.post(
                    f"{base_url.rstrip('/')}/api/v1/conversations/{seeded_conversation_id}/goal",
                    json=goal_payload,
                    headers=headers,
                    timeout=timeout_s,
                )
                if goal_response.status_code != 201:
                    raise ValueError(f"Goal seed failed: HTTP {goal_response.status_code}: {goal_response.text[:500]}")
                payload = {"trigger": "start", "conversation_id": seeded_conversation_id}
            elif conversation_id is not None:
                payload["conversation_id"] = conversation_id
            response = await client.post(
                f"{base_url.rstrip('/')}/internal/evals/{agent_id}/goal-turn",
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
            if response.status_code != 200:
                error_msg = f"HTTP {response.status_code}: {response.text[:500]}"
            else:
                goal_turn = EvalGoalTurnResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            error_msg = str(exc)

    transcript = goal_turn.transcript if goal_turn is not None else []
    root_text = [
        part.content
        for part in transcript
        if part.part_type == "agent_text" and part.parent_call_id is None and part.content is not None
    ]
    direct_tool_calls = [
        part.tool_name for part in transcript if part.part_type == "tool_request" and part.tool_name is not None
    ]
    sub_agent_calls = [
        part.tool_name for part in transcript if part.part_type == "sub_agent_request" and part.tool_name is not None
    ]
    tool_calls = [
        part.tool_name
        for part in transcript
        if part.part_type in {"tool_request", "sub_agent_request"} and part.tool_name is not None
    ]
    hidden_seed = next(
        (part.id for part in transcript if part.part_type == "user"),
        "",
    )
    elapsed_ms = (time.perf_counter() - started_at) * 1000
    return EvalRunResult(
        eval_id=eval_id,
        turn_index=turn_index,
        run_index=run_index,
        agent_id=agent_id,
        agent_name=agent_name,
        root_agent_name=root_agent_name,
        turn_target_agent_name=agent_name,
        user_message=user_message,
        response="\n".join(root_text),
        tool_calls=tool_calls,
        direct_tool_calls=direct_tool_calls,
        sub_agent_calls=sub_agent_calls,
        latency_ms=elapsed_ms,
        tag=tag,
        status="crash" if error_msg else tag,
        error=error_msg,
        conversation_id=goal_turn.conversation_id if goal_turn is not None else conversation_id,
        message_id=hidden_seed,
        conversation_run_id=goal_turn.conversation_run_id if goal_turn is not None else None,
        goal_state=goal_turn.goal.model_dump(mode="json") if goal_turn is not None else None,
        goal_continuations=(
            [item.model_dump(mode="json") for item in goal_turn.continuations] if goal_turn is not None else []
        ),
        events=[item.model_dump(mode="json") for item in transcript],
    )


_GUARDRAIL_ENRICH_MAX_WAIT_SECONDS = 12.0
_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS = 0.25
_GUARDRAIL_ENRICH_TERMINAL_SETTLE_SECONDS = 2.5
_RUN_CONTEXT_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _extract_conversation_run_id(events: list[dict]) -> str | None:
    """Read conversation_run_id from the stream_run_started envelope event."""
    for event in events:
        if event.get("type") != "stream_run_started":
            continue
        content = event.get("content")
        if not isinstance(content, dict):
            continue
        run_id = content.get("conversation_run_id")
        if isinstance(run_id, str) and run_id.strip():
            return run_id.strip()
    return None


def _guardrail_evaluation_ready(run_context: dict | None) -> bool:
    if not isinstance(run_context, dict):
        return False
    guardrails = run_context.get("guardrails")
    if not isinstance(guardrails, dict):
        return False
    evaluations = guardrails.get("evaluations")
    return isinstance(evaluations, dict) and any(
        isinstance(evaluation, dict) and bool(evaluation.get("status")) for evaluation in evaluations.values()
    )


def _run_context_is_terminal(run_context: dict) -> bool:
    status = run_context.get("status")
    return isinstance(status, str) and status in _RUN_CONTEXT_TERMINAL_STATUSES


def _run_context_has_guardrails(run_context: dict) -> bool:
    return isinstance(run_context.get("guardrails"), dict)


async def _fetch_eval_conversation_run_context(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    conversation_run_id: str,
) -> dict | None:
    """Poll the internal eval run-context endpoint until guardrails finish or timeout."""
    url = f"{base_url.rstrip('/')}{auth_context.endpoint_prefix}/runs/{conversation_run_id}"
    deadline = time.perf_counter() + _GUARDRAIL_ENRICH_MAX_WAIT_SECONDS
    last_payload: dict | None = None
    terminal_without_guardrails_at: float | None = None

    while time.perf_counter() < deadline:
        try:
            resp = await client.get(url, headers=auth_context.headers, timeout=10.0)
        except httpx.HTTPError:
            await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)
            continue

        if resp.status_code == 404:
            await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)
            continue
        if resp.status_code != 200:
            await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)
            continue

        try:
            payload = resp.json()
        except ValueError:
            await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)
            continue
        if not isinstance(payload, dict):
            await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)
            continue
        last_payload = payload
        if _guardrail_evaluation_ready(payload):
            return payload
        if _run_context_is_terminal(payload) and not _run_context_has_guardrails(payload):
            if terminal_without_guardrails_at is None:
                terminal_without_guardrails_at = time.perf_counter()
            elif time.perf_counter() - terminal_without_guardrails_at >= _GUARDRAIL_ENRICH_TERMINAL_SETTLE_SECONDS:
                return payload
        else:
            terminal_without_guardrails_at = None
        await asyncio.sleep(_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS)

    return last_payload


async def _enrich_result_run_context(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    result: EvalRunResult,
) -> None:
    """Attach conversation-run guardrail metadata for eval trace debugging."""
    conversation_run_id = _extract_conversation_run_id(result.events)
    if not conversation_run_id:
        return

    result.conversation_run_id = conversation_run_id
    try:
        run_context = await _fetch_eval_conversation_run_context(
            client,
            base_url,
            auth_context,
            conversation_run_id,
        )
    except Exception as exc:  # noqa: BLE001 - enrichment must never fail the eval turn
        print(f"  {_WARN} Failed to fetch run context for {result.eval_id}: {exc}")
        return

    if run_context is not None:
        result.run_context = run_context


def _headers_for_agent_lookup(auth: AuthContext | EvalRequestAuth | None) -> tuple[str, dict[str, str]]:
    if auth is None:
        return "/api/v1/agents", {}
    if isinstance(auth, AuthContext):
        endpoint = "/internal/evals/agents" if auth.endpoint_prefix == "/internal/evals" else "/api/v1/agents"
        return endpoint, dict(auth.headers)
    endpoint = "/internal/evals/agents" if auth.mode == "m2m" else "/api/v1/agents"
    return endpoint, _build_request_headers(auth, content_type=None)


async def _resolve_agent_id(
    client: httpx.AsyncClient,
    base_url: str,
    agent_name: str,
    auth: AuthContext | EvalRequestAuth | None = None,
) -> str:
    """Look up the agent_id by name via the HTTP API."""
    fallback_agent_id = STATIC_AGENT_IDS_BY_NAME.get(agent_name)
    endpoint, headers = _headers_for_agent_lookup(auth)
    try:
        resp = await client.get(
            f"{base_url.rstrip('/')}{endpoint}",
            headers=headers,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
    except httpx.TimeoutException as exc:
        if fallback_agent_id:
            print(
                f"  {_WARN} Timed out resolving {agent_name} via {base_url.rstrip('/')}{endpoint}; "
                f"falling back to static agent id {fallback_agent_id}"
            )
            return fallback_agent_id
        raise ValueError(
            f"Timed out resolving agent '{agent_name}' via {base_url.rstrip('/')}{endpoint}. "
            "Pass --agent-id to bypass catalog lookup."
        ) from exc
    if resp.status_code != 200:
        if fallback_agent_id:
            print(
                f"  {_WARN} Failed to list agents via {base_url.rstrip('/')}{endpoint} (HTTP {resp.status_code}); "
                f"falling back to static agent id {fallback_agent_id}"
            )
            return fallback_agent_id
        raise ValueError(f"Failed to list agents: HTTP {resp.status_code}")

    agents_payload = _extract_agents_from_payload(resp.json())
    for agent in agents_payload:
        if str(agent.get("name") or "").strip() == agent_name:
            agent_id = str(agent.get("id") or agent.get("agent_id") or "").strip()
            if agent_id:
                return agent_id

    if fallback_agent_id:
        print(
            f"  {_WARN} Agent '{agent_name}' missing from catalog; falling back to static agent id {fallback_agent_id}"
        )
        return fallback_agent_id
    raise ValueError(f"Agent '{agent_name}' not found via {base_url.rstrip('/')}{endpoint}")


async def _resolve_run_targets(
    *,
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    agent_scope: str,
    selection: str,
    explicit_agent_id: str | None,
    explicit_agent_name: str | None,
    datasets: list[EvalDataset],
) -> tuple[list[AgentTarget], list[AgentTarget], dict[str, AgentTarget], dict[str, AgentTarget]]:
    if selection == "single" and explicit_agent_id:
        resolved_name = (
            explicit_agent_name
            or next((_normalize_agent_ref(dataset.agent) for dataset in datasets if dataset.agent), None)
            or "MainAgent"
        )
        target = AgentTarget(id=explicit_agent_id, name=resolved_name)
        return [target], [target], {target.id: target}, {target.name.casefold(): target}

    include_subagents = agent_scope == "all"

    try:
        available_agents = await _list_available_agents(
            client,
            base_url,
            auth_context,
            include_subagents=include_subagents,
        )
        by_id, by_name = _index_agents(available_agents)
    except ValueError:
        if selection != "single":
            raise

        fallback_name = explicit_agent_name or next((ds.agent for ds in datasets if ds.agent), None) or "MainAgent"
        if explicit_agent_id:
            target = AgentTarget(id=explicit_agent_id, name=explicit_agent_name or fallback_name)
        else:
            target = AgentTarget(
                id=await _resolve_agent_id(client, base_url, fallback_name, auth_context),
                name=fallback_name,
            )
        return [target], [target], {target.id: target}, {target.name.casefold(): target}

    if selection == "all":
        return available_agents, available_agents, by_id, by_name

    if selection == "dataset":
        refs: list[str] = []
        for dataset in datasets:
            dataset_ref = _normalize_agent_ref(dataset.agent)
            if dataset_ref:
                refs.append(dataset_ref)
        if not refs:
            default_ref = (
                _normalize_agent_ref(explicit_agent_id) or _normalize_agent_ref(explicit_agent_name) or "MainAgent"
            )
            refs.append(default_ref)
        targets = _unique_agents([_resolve_agent_target(ref, by_id, by_name) for ref in refs])
        return available_agents, targets, by_id, by_name

    default_ref = _normalize_agent_ref(explicit_agent_id) or _normalize_agent_ref(explicit_agent_name) or "MainAgent"
    target = _resolve_agent_target(default_ref, by_id, by_name)
    return available_agents, [target], by_id, by_name


def _dataset_has_turn_agent_overrides(dataset: EvalDataset) -> bool:
    return any(_normalize_agent_ref(turn.agent) for turn in dataset.turns)


def _resolve_dataset_root_target(
    *,
    dataset: EvalDataset,
    by_id: dict[str, AgentTarget],
    by_name: dict[str, AgentTarget],
) -> AgentTarget:
    dataset_default_ref = _normalize_agent_ref(dataset.agent)
    if dataset_default_ref:
        return _resolve_agent_target(dataset_default_ref, by_id, by_name)

    first_turn_ref = next((_normalize_agent_ref(turn.agent) for turn in dataset.turns if turn.agent), None)
    if first_turn_ref:
        return _resolve_agent_target(first_turn_ref, by_id, by_name)

    return _resolve_agent_target("MainAgent", by_id, by_name)


@dataclass
class _RunAbortState:
    consecutive_instant_failures: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class _ReplayWorkItem:
    dataset: EvalDataset
    root_target: AgentTarget
    run_index: int


@dataclass
class _ReplayWorkResult:
    total_turns: int = 0
    total_errors: int = 0
    aborted: bool = False
    skipped: bool = False


async def _replay_work_item(
    *,
    client: httpx.AsyncClient,
    args: argparse.Namespace,
    auth_context: AuthContext,
    by_id: dict[str, AgentTarget],
    by_name: dict[str, AgentTarget],
    item: _ReplayWorkItem,
    run_log_path: str,
    trace_jsonl_path: str,
    semaphore: asyncio.Semaphore,
    write_lock: asyncio.Lock,
    print_lock: asyncio.Lock,
    abort_event: asyncio.Event,
    abort_state: _RunAbortState,
) -> _ReplayWorkResult:
    """Replay one scenario/root/repeat unit; turns stay sequential within the unit."""
    if abort_event.is_set():
        return _ReplayWorkResult(skipped=True)

    async with semaphore:
        if abort_event.is_set():
            return _ReplayWorkResult(skipped=True)

        if not await _check_server(client, args.base_url):
            async with print_lock:
                print(
                    f"\n  {_WARN} Server unreachable — waiting up to "
                    f"{args.server_wait_seconds:.0f}s for AgentFlow to recover..."
                )
            if not await _wait_for_server(
                client,
                args.base_url,
                timeout_s=args.server_wait_seconds,
                print_lock=print_lock,
            ):
                abort_event.set()
                async with print_lock:
                    print(
                        f"\n  {_FAIL} Server still unreachable after "
                        f"{args.server_wait_seconds:.0f}s — aborting remaining scenarios."
                    )
                return _ReplayWorkResult(skipped=True)
            async with print_lock:
                print(f"  {_PASS} Server recovered — resuming replay.")

        async with abort_state.lock:
            abort_state.consecutive_instant_failures = 0

        dataset = item.dataset
        root_target = item.root_target
        run_index = item.run_index
        root_slug = _slugify(root_target.name)
        eval_run_id = f"{dataset.id}__root_{root_slug}"
        repeat_suffix = f" run {run_index + 1}/{args.repeat}" if args.repeat > 1 else ""
        async with print_lock:
            print(f"Replaying {dataset.id} as root '{root_target.name}' ({len(dataset.turns)} turns{repeat_suffix})...")

        conversation_id: str | None = None
        run_prefix = f"r{run_index} " if args.repeat > 1 else ""
        total_turns = 0
        total_errors = 0
        dataset_default_ref = dataset.agent if args.agent_selection == "dataset" else None

        for turn_index, turn in enumerate(dataset.turns):
            if abort_event.is_set():
                break

            turn_target = _resolve_dataset_turn_target(
                turn_agent_ref=turn.agent,
                dataset_agent_ref=dataset_default_ref,
                root_target=root_target,
                by_id=by_id,
                by_name=by_name,
            )

            if "goal-mode" in dataset.tags:
                result = await _replay_unattended_goal_turn(
                    client=client,
                    base_url=args.base_url,
                    auth_context=auth_context,
                    agent_id=turn_target.id,
                    agent_name=turn_target.name,
                    root_agent_name=root_target.name,
                    conversation_id=conversation_id,
                    user_message=turn.user_message,
                    eval_id=eval_run_id,
                    scenario_id=dataset.id,
                    turn_index=turn_index,
                    run_index=run_index,
                    tag=args.tag,
                    timeout_s=args.timeout,
                )
            else:
                result = await _replay_turn(
                    client=client,
                    base_url=args.base_url,
                    auth_context=auth_context,
                    agent_id=turn_target.id,
                    agent_name=turn_target.name,
                    root_agent_name=root_target.name,
                    conversation_id=conversation_id,
                    user_message=turn.user_message,
                    eval_id=eval_run_id,
                    turn_index=turn_index,
                    run_index=run_index,
                    tag=args.tag,
                    model=args.model,
                    temperature=args.temperature,
                    client_timezone=args.client_timezone,
                    timeout_s=args.timeout,
                    guardrails_enabled=dataset.guardrails_enabled,
                    reasoning_effort=args.reasoning_effort,
                )
            can_continue_conversation = _enforce_conversation_continuity(
                result,
                has_followup_turn=turn_index + 1 < len(dataset.turns),
            )

            result.reference_response = turn.reference_response
            result.reference_tool_calls = list(turn.reference_tool_calls)

            description = f"{_tsv_cell(turn.user_message[:60])} - {args.tag}"
            async with write_lock:
                _append_tsv_row(args.output, result, description)
                _append_run_log(run_log_path, result)
                _append_trace_jsonl(trace_jsonl_path, result)

            conversation_id = result.conversation_id

            status_icon = "x" if result.error else "ok"
            tools_str = ",".join(result.direct_tool_calls[:3]) or "-"
            sub_agents_str = ",".join(result.sub_agent_calls[:2]) or "-"
            tasks_str = ",".join(result.task_calls[:2]) or "-"
            async with print_lock:
                print(
                    f"  {run_prefix}t{turn_index}: [{status_icon}] agent={turn_target.name} "
                    f"{result.latency_ms:.0f}ms ${result.cost_usd:.4f} "
                    f"tools=[{tools_str}] sub_agents=[{sub_agents_str}] tasks=[{tasks_str}]"
                )

            total_turns += 1
            if result.error:
                total_errors += 1

            should_abort = False
            async with abort_state.lock:
                if result.error:
                    if result.latency_ms < 100:
                        abort_state.consecutive_instant_failures += 1
                    else:
                        abort_state.consecutive_instant_failures = 0
                else:
                    abort_state.consecutive_instant_failures = 0
                should_abort = abort_state.consecutive_instant_failures >= 3

            if not can_continue_conversation:
                async with print_lock:
                    print(f"  {_FAIL} Missing conversation id — skipping remaining turns in this repeat.")
                break

            if should_abort:
                abort_event.set()
                async with print_lock:
                    print(f"\n  {_FAIL} 3 consecutive instant failures — server appears down. Aborting.")
                return _ReplayWorkResult(
                    total_turns=total_turns,
                    total_errors=total_errors,
                    aborted=True,
                )

        return _ReplayWorkResult(total_turns=total_turns, total_errors=total_errors)


def _print_scenarios(scenarios: list[dict]) -> None:
    """Print available scenario ids with agent and turn count."""
    print(f"Scenarios in dataset ({len(scenarios)}):")
    for scenario in scenarios:
        print(
            f"  - {scenario['id']}  agent={scenario.get('agent') or 'MainAgent'}  "
            f"turns={scenario.get('turn_count', '?')}"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Replay eval scenarios via agent HTTP API")
    dataset_source = parser.add_mutually_exclusive_group(required=True)
    dataset_source.add_argument("--dataset", help="Remote eval dataset id from the CF dashboard")
    dataset_source.add_argument("--dataset-file", help="Local EvalDataset JSON file (run-only; never hosted)")
    parser.add_argument(
        "--scenario-id",
        action="append",
        default=[],
        help="Only run the given scenario id. Repeat to run multiple scenarios.",
    )
    parser.add_argument("--list-scenarios", action="store_true", help="List scenario ids in the dataset and exit")
    parser.add_argument(
        "--model",
        default=os.environ.get("EVAL_MODEL"),
        help="Model override for replay (default: EVAL_MODEL env or agent config). "
        "May be encoded as provider/model@effort.",
    )
    parser.add_argument(
        "--reasoning-effort",
        default=os.environ.get("EVAL_REASONING_EFFORT") or None,
        choices=sorted(REASONING_EFFORTS),
        help="Reasoning effort override for replay (none/low/medium/high/xhigh/max)",
    )
    parser.add_argument("--temperature", type=float, default=None, help="Temperature override")
    parser.add_argument(
        "--client-timezone",
        default=DEFAULT_CLIENT_TIMEZONE,
        help=("IANA timezone sent as client_timezone on each replay (default: EVAL_CLIENT_TIMEZONE env or UTC)"),
    )
    parser.add_argument(
        "--eval-environment",
        choices=["demo", "core", "misdirection"],
        default=None,
        help=(
            "Use a deterministic eval environment through protected /internal/evals chat "
            "(scoped M2M, or explicitly opted-in unauthenticated access for local development)"
        ),
    )
    parser.add_argument(
        "--allow-unauthenticated-eval-environment",
        dest="allow_unauthenticated_eval_environment",
        action="store_true",
        help=(
            "Allow --eval-environment with --auth-mode none; use only against a local server "
            "with DEV_AUTH_BYPASS enabled"
        ),
    )
    parser.add_argument("--tag", default="baseline", help="Tag for this run")
    parser.add_argument(
        "--output",
        default="results.tsv",
        help="Output TSV path; concurrent runner processes must use distinct paths",
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="AgentFlow server URL")
    parser.add_argument("--agent-id", default=DEFAULT_AGENT_ID, help="Agent ID (used when --agent-selection=single)")
    parser.add_argument("--agent-name", default=None, help="Agent name (used when --agent-selection=single)")
    parser.add_argument(
        "--agent-selection",
        choices=["single", "dataset", "all"],
        default=DEFAULT_AGENT_SELECTION,
        help="How to pick agents for replay: single, dataset, or all",
    )
    parser.add_argument(
        "--agent-scope",
        choices=["roots", "all"],
        default=DEFAULT_AGENT_SCOPE,
        help="Agent listing scope: roots excludes sub-agents, all includes sub-agents",
    )
    parser.add_argument(
        "--auth-mode",
        choices=["auto", "none", "user", "m2m", "dev-bypass"],
        default=DEFAULT_AUTH_MODE,
        help="Auth mode for eval replay; dev-bypass targets /internal/evals on a local DEV_AUTH_BYPASS server",
    )
    parser.add_argument("--auth-token", default=None, help="Bearer token for user-auth replay or pre-minted M2M token")
    parser.add_argument("--m2m-tenant", default=None, help=f"Tenant header value for M2M mode ({SNC_TENANT_HEADER})")
    parser.add_argument("--m2m-user-id", default=None, help=f"User ID header value for M2M mode ({SNC_USERID_HEADER})")
    parser.add_argument("--m2m-auth0-domain", default=None, help="Auth0 domain for M2M token minting")
    parser.add_argument("--m2m-client-id", default=None, help="Auth0 client ID for M2M token minting")
    parser.add_argument("--m2m-client-secret", default=None, help="Auth0 client secret for M2M token minting")
    parser.add_argument("--m2m-audience", default=None, help="Auth0 audience for M2M token minting")
    parser.add_argument("--m2m-scope", default=None, help="Optional scope for M2M token minting")
    parser.add_argument("--m2m-token-url", default=None, help="Explicit Auth0 token URL for M2M token minting")
    parser.add_argument(
        "--m2m-tenant-param-name",
        default=None,
        help="Auth0 token request field name for tenant (default: tenant)",
    )
    parser.add_argument("--skip-preflight", action="store_true", help="Skip dependency checks before running")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help=(
            "Replay each scenario this many times (k) to measure consistency (Pass^k). "
            "Each repeat runs in its own conversation; rows are tagged with run_index 0..k-1."
        ),
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=(
            "Maximum number of scenario/root/repeat units to replay concurrently "
            "(default: EVAL_CONCURRENCY env or 1). Turns within a unit stay sequential."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TURN_TIMEOUT_S,
        help=(f"Per-turn SSE timeout in seconds (default: EVAL_TURN_TIMEOUT_S env or {DEFAULT_TURN_TIMEOUT_S:g})"),
    )
    parser.add_argument(
        "--server-wait-seconds",
        type=float,
        default=DEFAULT_SERVER_WAIT_S,
        help=(
            "When AgentFlow restarts mid-replay, wait this long for /health to recover "
            f"(default: EVAL_SERVER_WAIT_SECONDS env or {DEFAULT_SERVER_WAIT_S:g})"
        ),
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip scenarios already present in --output and append new rows (for retry after partial runs)",
    )
    return parser


async def main():
    args = _build_parser().parse_args()

    if args.repeat < 1:
        print(f"ERROR: --repeat must be >= 1, got {args.repeat}", file=sys.stderr)
        sys.exit(1)
    if args.concurrency < 1:
        print(f"ERROR: --concurrency must be >= 1, got {args.concurrency}", file=sys.stderr)
        sys.exit(1)

    try:
        args.model, args.reasoning_effort = resolve_model_target(args.model, args.reasoning_effort)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.list_scenarios:
        try:
            if args.dataset_file:
                datasets = load_local_eval_scenarios(args.dataset_file, args.scenario_id)
                scenarios = [
                    {
                        "id": dataset.id,
                        "agent": dataset.agent,
                        "turn_count": len(dataset.turns),
                    }
                    for dataset in datasets
                ]
            else:
                scenarios = list_remote_scenarios(args.dataset)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        if args.scenario_id and not args.dataset_file:
            requested_ids = list(dict.fromkeys(args.scenario_id))
            requested_set = set(requested_ids)
            scenarios = [scenario for scenario in scenarios if scenario["id"] in requested_set]
            found_ids = {scenario["id"] for scenario in scenarios}
            missing = [scenario_id for scenario_id in requested_ids if scenario_id not in found_ids]
            if missing:
                dataset_label = args.dataset_file or args.dataset
                print(
                    f"ERROR: Unknown scenario id(s) for dataset '{dataset_label}': {', '.join(missing)}",
                    file=sys.stderr,
                )
                sys.exit(1)
        _print_scenarios(scenarios)
        return

    try:
        if args.dataset_file:
            datasets = load_local_eval_scenarios(args.dataset_file, args.scenario_id)
        else:
            datasets = load_eval_scenarios(args.dataset, args.scenario_id)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    run_log_path = _run_log_path_for_results(args.output)
    trace_jsonl_path = _trace_path_for_results(args.output)
    _prepare_output_files(
        results_path=args.output,
        run_log_path=run_log_path,
        trace_jsonl_path=trace_jsonl_path,
        resume=args.resume,
    )

    async with httpx.AsyncClient() as client:
        try:
            eval_auth = await _resolve_eval_auth(client, args)
            auth_context = _with_eval_environment(
                _auth_context_from_eval_auth(eval_auth),
                args.eval_environment,
                allow_unauthenticated=args.allow_unauthenticated_eval_environment,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)

        if not args.skip_preflight and not await run_preflight(client, args.base_url, eval_auth):
            sys.exit(1)

        if args.model and not await _check_model_access(client, args.base_url, eval_auth, args.model):
            sys.exit(1)

        try:
            _, root_targets, by_id, by_name = await _resolve_run_targets(
                client=client,
                base_url=args.base_url,
                auth_context=auth_context,
                agent_scope=args.agent_scope,
                selection=args.agent_selection,
                explicit_agent_id=args.agent_id,
                explicit_agent_name=args.agent_name,
                datasets=datasets,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(1)

        root_names = ", ".join(target.name for target in root_targets)
        print(f"Server: {args.base_url}")
        if eval_auth.mode == "m2m":
            print(f"Auth: m2m tenant={eval_auth.tenant} user={eval_auth.user_id}")
        elif eval_auth.mode == "user":
            print("Auth: user bearer token")
        elif eval_auth.mode == "dev-bypass":
            print("Auth: dev-bypass (requires DEV_AUTH_BYPASS on the local server)")
        else:
            print("Auth: none (requires DEV_AUTH_BYPASS or public endpoints)")
        print(f"Selection: {args.agent_selection} | Scope: {args.agent_scope} | Roots: {root_names}")
        if args.concurrency > 1:
            print(f"Concurrency: {args.concurrency}")

        work_items: list[_ReplayWorkItem] = []
        for dataset in datasets:
            dataset_roots = root_targets
            if args.agent_selection == "all" and _dataset_has_turn_agent_overrides(dataset):
                dataset_roots = [
                    _resolve_dataset_root_target(
                        dataset=dataset,
                        by_id=by_id,
                        by_name=by_name,
                    )
                ]
            for root_target in dataset_roots:
                for run_index in range(args.repeat):
                    work_items.append(
                        _ReplayWorkItem(
                            dataset=dataset,
                            root_target=root_target,
                            run_index=run_index,
                        )
                    )

        completed_turns = _completed_turn_counts(args.output) if args.resume else {}
        if completed_turns:
            before = len(work_items)
            work_items = [item for item in work_items if not _work_item_is_complete(item, completed_turns)]
            skipped = before - len(work_items)
            if skipped:
                print(f"Resume: skipping {skipped} scenario(s) already in {args.output}")

        if not work_items:
            print(f"\nDone: 0 turns (all scenarios already present in {args.output})")
            print(f"Results: {args.output}")
            return

        semaphore = asyncio.Semaphore(args.concurrency)
        write_lock = asyncio.Lock()
        print_lock = asyncio.Lock()
        abort_event = asyncio.Event()
        abort_state = _RunAbortState()

        raw_results = await asyncio.gather(
            *[
                _replay_work_item(
                    client=client,
                    args=args,
                    auth_context=auth_context,
                    by_id=by_id,
                    by_name=by_name,
                    item=item,
                    run_log_path=run_log_path,
                    trace_jsonl_path=trace_jsonl_path,
                    semaphore=semaphore,
                    write_lock=write_lock,
                    print_lock=print_lock,
                    abort_event=abort_event,
                    abort_state=abort_state,
                )
                for item in work_items
            ],
            return_exceptions=True,
        )

        work_results: list[_ReplayWorkResult] = []
        for item, result in zip(work_items, raw_results, strict=True):
            if isinstance(result, BaseException):
                print(f"  {_FAIL} Replay failed for {item.dataset.id}: {result}")
                work_results.append(_ReplayWorkResult(total_errors=1))
                continue
            work_results.append(result)

        total_turns = sum(result.total_turns for result in work_results)
        total_errors = sum(result.total_errors for result in work_results)

    print(f"\nDone: {total_turns} turns, {total_errors} errors")
    print(f"Results: {args.output}")
    print(f"Run log: {run_log_path}")
    print(f"Trace JSONL: {trace_jsonl_path}")


if __name__ == "__main__":
    asyncio.run(main())
