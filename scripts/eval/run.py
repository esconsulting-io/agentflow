"""Replay eval datasets through the agent HTTP API and measure latency/cost.

Hits the real chat endpoints so auth, tool credentials, context aggregation,
and persistence all behave identically to production:
- user mode: /agent/{id}/chat
- m2m mode: /internal/evals/{id}/chat

Usage:
    python -m scripts.eval.run \
        --dataset eval_datasets/core_workflows.json \
        --tag baseline \
        --output eval_datasets/results.tsv
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

from scripts.eval.models import EvalDataset, EvalRunResult

load_dotenv(override=True)

DEFAULT_BASE_URL = os.environ.get("AGENTFLOW_URL", "http://localhost:8000")
DEFAULT_AGENT_ID = os.environ.get("EVAL_AGENT_ID", "")
SNC_TENANT_HEADER = "snc-tenant"
SNC_USERID_HEADER = "snc-userid"

# ---------------------------------------------------------------------------
# Preflight checks
# ---------------------------------------------------------------------------

_PASS = "\033[32m[ok]\033[0m"
_FAIL = "\033[31m[FAIL]\033[0m"
_WARN = "\033[33m[WARN]\033[0m"


@dataclass(frozen=True)
class AuthContext:
    mode: str
    endpoint_prefix: str
    headers: dict[str, str]


def _normalize_auth0_domain(domain: str) -> str:
    stripped = domain.strip().rstrip("/")
    if not stripped:
        raise ValueError("Auth0 domain cannot be empty")
    if stripped.startswith("https://"):
        return stripped
    if stripped.startswith("http://"):
        return "https://" + stripped[len("http://") :]
    return f"https://{stripped}"


async def _mint_m2m_bearer_token(
    *,
    client: httpx.AsyncClient,
    domain: str,
    client_id: str,
    client_secret: str,
    audience: str,
) -> str:
    token_url = f"{_normalize_auth0_domain(domain)}/oauth/token"
    resp = await client.post(
        token_url,
        json={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "audience": audience,
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise ValueError(f"Auth0 token request failed: HTTP {resp.status_code} — {resp.text[:200]}")

    payload = resp.json()
    token = payload.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Auth0 token response missing access_token")
    return token.strip()


def _resolve_cli_or_env(value: str | None, *env_keys: str) -> str | None:
    if value and value.strip():
        return value.strip()
    for key in env_keys:
        env_value = os.getenv(key)
        if env_value and env_value.strip():
            return env_value.strip()
    return None


async def _build_auth_context(client: httpx.AsyncClient, args: argparse.Namespace) -> AuthContext:
    if args.auth_mode == "user":
        headers: dict[str, str] = {}
        if args.auth_token:
            headers["Authorization"] = f"Bearer {args.auth_token}"
        return AuthContext(mode="user", endpoint_prefix="/agent", headers=headers)

    tenant = _resolve_cli_or_env(args.m2m_tenant, "EVAL_M2M_TENANT")
    user_id = _resolve_cli_or_env(args.m2m_user_id, "EVAL_M2M_USER_ID")
    domain = _resolve_cli_or_env(
        args.m2m_auth0_domain,
        "AGENTFLOW_M2M_AUTH0_DOMAIN",
        "AUTH0_M2M_DOMAIN",
        "AUTH0_DOMAIN",
    )
    client_id = _resolve_cli_or_env(
        args.m2m_client_id,
        "AGENTFLOW_M2M_AUTH0_CLIENT_ID",
        "AUTH0_M2M_CLIENT_ID",
    )
    client_secret = _resolve_cli_or_env(
        args.m2m_client_secret,
        "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
        "AUTH0_M2M_CLIENT_SECRET",
    )
    audience = _resolve_cli_or_env(
        args.m2m_audience,
        "AGENTFLOW_M2M_AUTH0_AUDIENCE",
        "AUTH0_M2M_AUDIENCE",
        "AUTH0_AUDIENCE",
    )

    missing: list[str] = []
    if not tenant:
        missing.append("--m2m-tenant (or EVAL_M2M_TENANT)")
    if not user_id:
        missing.append("--m2m-user-id (or EVAL_M2M_USER_ID)")
    if not domain:
        missing.append("--m2m-auth0-domain (or AGENTFLOW_M2M_AUTH0_DOMAIN)")
    if not client_id:
        missing.append("--m2m-client-id (or AGENTFLOW_M2M_AUTH0_CLIENT_ID)")
    if not client_secret:
        missing.append("--m2m-client-secret (or AGENTFLOW_M2M_AUTH0_CLIENT_SECRET)")
    if not audience:
        missing.append("--m2m-audience (or AGENTFLOW_M2M_AUTH0_AUDIENCE)")

    if missing:
        raise ValueError(
            "M2M auth mode is missing required configuration:\n  - " + "\n  - ".join(missing),
        )

    token = await _mint_m2m_bearer_token(
        client=client,
        domain=domain,
        client_id=client_id,
        client_secret=client_secret,
        audience=audience,
    )
    return AuthContext(
        mode="m2m",
        endpoint_prefix="/internal/evals",
        headers={
            "Authorization": f"Bearer {token}",
            SNC_TENANT_HEADER: tenant,
            SNC_USERID_HEADER: user_id,
        },
    )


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
                s = info.get("status", "unknown") if isinstance(info, dict) else info
                if s != "healthy":
                    details.append(f"{name}={s}")
            suffix = f"  ({', '.join(details)})" if details else ""
            label = _PASS if status == "healthy" else _WARN
            print(f"  {label} Agentflow server: {status}{suffix}")
            return True
        print(f"  {_FAIL} Agentflow server: HTTP {resp.status_code} — {status}")
        return False
    except httpx.ConnectError:
        print(f"  {_FAIL} Agentflow server: connection refused at {base_url}")
        return False
    except (OSError, ValueError) as exc:
        print(f"  {_FAIL} Agentflow server: {exc}")
        return False


async def _check_graphql() -> bool:
    """Verify the GraphQL API is reachable and the bearer token is valid."""
    gql_url = os.getenv("GRAPHQL_DEFAULT_URL") or os.getenv("TASKS_GRAPHQL_URL")
    token = os.getenv("GRAPHQL_DEFAULT_BEARER_TOKEN") or os.getenv("BEARER_TOKEN")
    if not gql_url:
        print(f"  {_FAIL} GraphQL API: GRAPHQL_DEFAULT_URL not set")
        return False
    if not token:
        print(f"  {_FAIL} GraphQL API: GRAPHQL_DEFAULT_BEARER_TOKEN not set")
        return False

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                gql_url,
                json={"query": "{ __typename }"},
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                timeout=10.0,
            )
            data = resp.json()
            if resp.status_code == 200 and "data" in data:
                print(f"  {_PASS} GraphQL API: reachable, token valid")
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


async def run_preflight(client: httpx.AsyncClient, base_url: str, auth_mode: str) -> bool:
    """Run all preflight checks. Returns True if hard dependencies pass."""
    print("\n--- Preflight ---")

    if auth_mode == "user":
        server_ok, gql_ok, openai_ok = await asyncio.gather(
            _check_server(client, base_url),
            _check_graphql(),
            _check_openai(),
        )
    else:
        server_ok, openai_ok = await asyncio.gather(
            _check_server(client, base_url),
            _check_openai(),
        )
        gql_ok = True
        print(f"  {_PASS} GraphQL API: skipped in m2m mode (server-side credentials expected)")
    # Perplexity is optional — run after the parallel batch
    perplexity_ok = await _check_perplexity()

    all_hard = server_ok and gql_ok and openai_ok
    if not all_hard:
        print(f"\n  {_FAIL} Preflight failed — fix the errors above before running evals.")
    else:
        soft_warnings = "" if perplexity_ok else " (with warnings)"
        print(f"\n  {_PASS} Preflight passed{soft_warnings}")
    print()
    return all_hard


def _write_tsv_header(path: str) -> None:
    if os.path.exists(path):
        return
    with open(path, "w", encoding="utf-8") as f:
        f.write("eval_id\tquality_score\tlatency_ms\tcost_usd\tstatus\tdescription\n")


def _append_tsv_row(path: str, result: EvalRunResult, description: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(
            f"{result.eval_id}_t{result.turn_index}\t"
            f"0.000\t"
            f"{result.latency_ms:.0f}\t"
            f"{result.cost_usd:.6f}\t"
            f"{result.status}\t"
            f"{description}\n"
        )


def _append_run_log(path: str, result: EvalRunResult) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"--- {result.eval_id}_t{result.turn_index} ---\n")
        f.write(f"model: {result.model}\n")
        f.write(f"tag: {result.tag}\n")
        f.write(f"user: {result.user_message}\n")
        f.write(f"tools_called: {', '.join(result.tool_calls) or 'none'}\n")
        f.write(f"response_length: {len(result.response)}\n")
        f.write(f"latency_ms: {result.latency_ms:.0f}\n")
        f.write(f"cost_usd: {result.cost_usd:.6f}\n")
        f.write(f"tokens_in: {result.tokens_in}\n")
        f.write(f"tokens_out: {result.tokens_out}\n")
        if result.error:
            f.write(f"error: {result.error}\n")
        f.write(f"response: {result.response}\n")
        f.write("---\n\n")


_ARTIFACT_MARKER_RE = re.compile(r"\[artifact:([^:]+):([^:]+):[^\]]*\]")


def _strip_artifact_markers(text: str) -> str:
    """Remove all artifact marker tags from text, leaving any surrounding prose."""
    return _ARTIFACT_MARKER_RE.sub("", text).strip()


def _extract_artifact_ids(text: str) -> list[tuple[str, str]]:
    """Extract (artifact_type, artifact_id) pairs from artifact markers in text."""
    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for match in _ARTIFACT_MARKER_RE.finditer(text):
        artifact_type, artifact_id = match.group(1), match.group(2)
        if artifact_id not in seen:
            seen.add(artifact_id)
            results.append((artifact_type, artifact_id))
    return results


def _summarize_artifact_content(artifact_type: str, content: dict) -> str:
    """Build a human-readable summary from artifact content for eval scoring."""
    if artifact_type == "draft_email":
        parts = []
        if content.get("to"):
            parts.append(f"To: {content['to']}")
        if content.get("subject"):
            parts.append(f"Subject: {content['subject']}")
        if content.get("body"):
            body = content["body"]
            if len(body) > 500:
                body = body[:500] + "..."
            parts.append(f"Body: {body}")
        return "[Email Draft]\n" + "\n".join(parts) if parts else "[Email Draft] (empty)"

    if artifact_type in ("draft_task", "draft_scheduled_task"):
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

    # Fallback: dump keys with values
    summary_parts = [f"{k}: {v}" for k, v in content.items() if v and k not in ("id", "created_at", "updated_at")]
    return f"[{artifact_type}]\n" + "\n".join(summary_parts[:10]) if summary_parts else f"[{artifact_type}] (empty)"


async def _fetch_artifact_summaries(
    client: httpx.AsyncClient,
    base_url: str,
    text: str,
    headers: dict[str, str],
) -> str:
    """Extract artifact IDs from response text, fetch their content, and return a readable summary."""
    artifact_refs = _extract_artifact_ids(text)
    if not artifact_refs:
        return text

    summaries: list[str] = []
    for artifact_type, artifact_id in artifact_refs:
        try:
            resp = await client.get(f"{base_url}/artifacts/{artifact_id}", headers=headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                content = data.get("content", {})
                summaries.append(_summarize_artifact_content(artifact_type, content))
        except (httpx.HTTPError, KeyError, ValueError):
            summaries.append(f"[{artifact_type}] (fetch failed)")

    # Combine any non-marker prose with artifact summaries
    prose = _strip_artifact_markers(text)
    parts = [prose] if prose else []
    parts.extend(summaries)
    return "\n\n".join(parts) if parts else text


async def _replay_turn(
    client: httpx.AsyncClient,
    base_url: str,
    auth_context: AuthContext,
    agent_id: str,
    conversation_id: str,
    user_message: str,
    eval_id: str,
    turn_index: int,
    tag: str,
    model_override: str | None,
    temperature_override: float | None,
) -> EvalRunResult:
    """POST to the real chat endpoint and parse the response."""
    message_id = f"eval_msg_{uuid.uuid4().hex[:12]}"

    body: dict = {
        "message": user_message,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "stream": False,
        "verbose": True,
    }
    if model_override:
        body["model_override"] = model_override
    if temperature_override is not None:
        body["temperature_override"] = temperature_override

    headers: dict[str, str] = {"Content-Type": "application/json", **auth_context.headers}

    start = time.perf_counter()
    response_text = ""
    tool_calls: list[str] = []
    tokens_in = 0
    tokens_out = 0
    total_cost = 0.0
    model_used = model_override or ""
    error_msg: str | None = None

    try:
        resp = await client.post(
            f"{base_url.rstrip('/')}{auth_context.endpoint_prefix}/{agent_id}/chat",
            json=body,
            headers=headers,
            timeout=300.0,
        )

        if resp.status_code != 200:
            error_msg = f"HTTP {resp.status_code}: {resp.text[:500]}"
        else:
            data = resp.json()
            events = data.get("events", data if isinstance(data, list) else [])

            for event in events:
                etype = event.get("type", "")
                parent = event.get("parent_call_id")

                if etype == "start" and parent:
                    name = ""
                    content = event.get("content")
                    if isinstance(content, dict):
                        name = content.get("name", "")
                    if name:
                        tool_calls.append(name)

                elif etype == "end" and not parent:
                    content = event.get("content", {})
                    if isinstance(content, dict):
                        result = content.get("result", "")
                        if isinstance(result, str) and result:
                            response_text = result
                        tokens_in = content.get("input_tokens", 0) or 0
                        tokens_out = content.get("output_tokens", 0) or 0
                        total_cost = float(content.get("total_cost", 0) or 0)
                        models = content.get("models_used")
                        if isinstance(models, list) and models:
                            model_used = models[0]

                elif etype == "error":
                    content = event.get("content", {})
                    if isinstance(content, dict):
                        error_msg = content.get("error_message", str(content))
                    else:
                        error_msg = str(content)

    except httpx.TimeoutException:
        error_msg = "Request timed out (300s)"
    except (OSError, ValueError, RuntimeError) as exc:
        error_msg = str(exc)

    # Resolve artifact markers into readable content
    if response_text and _ARTIFACT_MARKER_RE.search(response_text):
        import contextlib

        with contextlib.suppress(Exception):
            response_text = await _fetch_artifact_summaries(client, base_url, response_text, headers)

    elapsed_ms = (time.perf_counter() - start) * 1000

    return EvalRunResult(
        eval_id=eval_id,
        turn_index=turn_index,
        user_message=user_message,
        response=response_text,
        tool_calls=list(dict.fromkeys(tool_calls)),
        latency_ms=elapsed_ms,
        cost_usd=total_cost,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=model_used,
        tag=tag,
        status="crash" if (error_msg and not response_text) else tag,
        error=error_msg,
    )


async def _resolve_agent_id(client: httpx.AsyncClient, base_url: str, agent_name: str) -> str:
    """Look up the agent_id by name via the HTTP API (GET /agents)."""
    resp = await client.get(f"{base_url}/agents", timeout=30.0)
    if resp.status_code != 200:
        raise ValueError(f"Failed to list agents: HTTP {resp.status_code}")
    agents = resp.json()
    if isinstance(agents, dict):
        agents = agents.get("agents", agents.get("data", []))
    for agent in agents:
        if agent.get("name") == agent_name:
            return agent["id"] if "id" in agent else agent["agent_id"]
    raise ValueError(f"Agent '{agent_name}' not found via {base_url}/agents")


async def main():
    parser = argparse.ArgumentParser(description="Replay eval datasets via agent HTTP API")
    parser.add_argument("--dataset", required=True, help="Path to eval dataset JSON")
    parser.add_argument("--model", default=None, help="Model override for replay")
    parser.add_argument("--temperature", type=float, default=None, help="Temperature override")
    parser.add_argument("--tag", default="baseline", help="Tag for this run")
    parser.add_argument("--output", default="results.tsv", help="Output TSV path")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="AgentFlow server URL")
    parser.add_argument("--agent-id", default=DEFAULT_AGENT_ID, help="Agent ID (UUID)")
    parser.add_argument("--agent-name", default="MainAgent", help="Agent name (resolved if --agent-id not set)")
    parser.add_argument("--auth-mode", choices=["user", "m2m"], default="user", help="Authentication mode")
    parser.add_argument("--auth-token", default=None, help="User bearer token (omit for dev bypass in user mode)")
    parser.add_argument("--m2m-tenant", default=None, help="Tenant header value for m2m mode (snc-tenant)")
    parser.add_argument("--m2m-user-id", default=None, help="User ID header value for m2m mode (snc-userid)")
    parser.add_argument("--m2m-auth0-domain", default=None, help="Auth0 domain for m2m token minting")
    parser.add_argument("--m2m-client-id", default=None, help="Auth0 client ID for m2m token minting")
    parser.add_argument("--m2m-client-secret", default=None, help="Auth0 client secret for m2m token minting")
    parser.add_argument("--m2m-audience", default=None, help="Auth0 audience for m2m token minting")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip dependency checks before running")
    args = parser.parse_args()

    with open(args.dataset, encoding="utf-8") as f:
        raw = json.load(f)
    datasets = [EvalDataset(**d) for d in raw] if isinstance(raw, list) else [EvalDataset(**raw)]

    run_log_path = args.output.replace(".tsv", "") + ".log"
    _write_tsv_header(args.output)

    async with httpx.AsyncClient() as client:
        try:
            auth_context = await _build_auth_context(client, args)
        except ValueError as exc:
            print(f"\n  {_FAIL} Auth configuration error: {exc}", file=sys.stderr)
            sys.exit(1)

        # --- Preflight checks ---
        if not args.skip_preflight and not await run_preflight(client, args.base_url, auth_context.mode):
            sys.exit(1)

        if auth_context.mode == "m2m" and not args.agent_id:
            print(
                f"\n  {_FAIL} m2m mode requires --agent-id (or EVAL_AGENT_ID). "
                "Agent-name lookup uses a user-only endpoint.",
                file=sys.stderr,
            )
            sys.exit(1)

        agent_id = args.agent_id
        if not agent_id:
            agent_id = await _resolve_agent_id(client, args.base_url, args.agent_name)
        print(f"Server: {args.base_url} | Agent: {agent_id} | Auth: {auth_context.mode}")

        total_turns = 0
        total_errors = 0
        consecutive_instant_failures = 0

        for ds_idx, ds in enumerate(datasets):
            # Liveness check between scenarios (skip before the first one)
            if ds_idx > 0:
                try:
                    health = await client.get(f"{args.base_url}/health", timeout=5.0)
                    if health.status_code != 200:
                        print(f"\n  {_FAIL} Server returned HTTP {health.status_code} — aborting remaining scenarios.")
                        break
                except (httpx.ConnectError, httpx.TimeoutException):
                    print(f"\n  {_FAIL} Server unreachable between scenarios — aborting remaining scenarios.")
                    break
                consecutive_instant_failures = 0

            print(f"Replaying {ds.id} ({len(ds.turns)} turns)...")

            conversation_id = f"eval_{ds.id}_{uuid.uuid4().hex[:8]}"

            scenario_aborted = False
            for i, turn in enumerate(ds.turns):
                result = await _replay_turn(
                    client=client,
                    base_url=args.base_url,
                    auth_context=auth_context,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    user_message=turn.user_message,
                    eval_id=ds.id,
                    turn_index=i,
                    tag=args.tag,
                    model_override=args.model,
                    temperature_override=args.temperature,
                )

                desc = turn.user_message[:60].replace("\t", " ")
                _append_tsv_row(args.output, result, f"{desc} - {args.tag}")
                _append_run_log(run_log_path, result)

                status_icon = "x" if result.error else "ok"
                tools_str = ",".join(result.tool_calls[:3]) or "-"
                print(f"  t{i}: [{status_icon}] {result.latency_ms:.0f}ms ${result.cost_usd:.4f} tools=[{tools_str}]")

                total_turns += 1
                if result.error:
                    total_errors += 1
                    # Detect cascading instant failures (server died)
                    if result.latency_ms < 100:
                        consecutive_instant_failures += 1
                    else:
                        consecutive_instant_failures = 0
                else:
                    consecutive_instant_failures = 0

                if consecutive_instant_failures >= 3:
                    print(f"\n  {_FAIL} 3 consecutive instant failures — server appears down. Aborting.")
                    scenario_aborted = True
                    break

            if scenario_aborted:
                break

    print(f"\nDone: {total_turns} turns, {total_errors} errors")
    print(f"Results: {args.output}")
    print(f"Run log: {run_log_path}")


if __name__ == "__main__":
    asyncio.run(main())
