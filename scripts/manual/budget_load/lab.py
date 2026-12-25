"""Operator-run multi-tenant budget lab against real API/worker processes.

Drives evaluation runs and direct ``/api/v1/llm/chat`` calls through driver-owned
AgentFlow deployments (see ``docs/budget-local-lab.md``
for the stack) and checks every financial invariant against the systems of
record: PostgreSQL attempt evidence and usage events, the Redis funder and user
counters, the controlled provider's request log, and the public API reports.

Every check appends to ``violations``; the command exits non-zero when any
invariant fails, so a regression is never reported as a passing run.

    scripts/run_budget_lab.sh accounting matrix
    scripts/run_budget_lab.sh accounting load
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from typing import Any
import uuid

import asyncpg
import httpx
import redis.asyncio as aioredis

from agentflow_core.budget.funder_authority import FunderFence, FunderRedisAuthority
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.identity.principal import local_dev_principal_ref
from agentflow_core.llm.model_dispatch import attach_provider_request_correlation
from agentflow_core.security.redaction import redact_text
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.usage_contracts.execution_charges import BillableLineItem
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.usd import SCALE

_ENCRYPTION_KEY = secrets.token_hex(32)
_SESSION_SECRET = secrets.token_urlsafe(48)

STARTUP_TIMEOUT_SECONDS = 180
DELIVERY_TIMEOUT_SECONDS = 240
SHED_RETRY_SECONDS = 60

TERMINAL_RUN = {"completed", "failed", "cancelled"}


@dataclass
class Tenant:
    key: str
    db: str
    base_url: str
    auth: str
    budget_provider: str
    credentials: tuple[str, ...]
    user_caps: bool
    token: str | None = None


@dataclass
class Lab:
    environment: str
    redis_url: str
    postgres_url: str
    fake_log: Path
    tenants: dict[str, Tenant]
    models: tuple[str, ...]
    agent_name: str
    violations: list[str] = field(default_factory=list)
    redis: Any = None
    workers: dict[str, OwnedProcess] = field(default_factory=dict)

    def check(self, condition: bool, message: str) -> bool:
        if not condition:
            self.violations.append(message)
            print(f"  VIOLATION: {message}", flush=True)
        return condition

    async def db(self, tenant: Tenant) -> asyncpg.Connection:
        return await asyncpg.connect(f"{self.postgres_url}/{tenant.db}")


# --------------------------------------------------------------------------- API access
_runtime_tokens: dict[tuple[str, str], str] = {}
_runtime_locks: dict[tuple[str, str], asyncio.Lock] = {}


async def client(tenant: Tenant, user: str) -> httpx.AsyncClient:
    if tenant.auth == "dev":
        headers = {"x-agentflow-tenant": tenant.db, "x-agentflow-user-id": user}
    else:
        # One runtime session per lab user, as a real client holds one session.
        async with _runtime_locks.setdefault((tenant.db, user), asyncio.Lock()):
            token = _runtime_tokens.get((tenant.db, user))
            if token is None:
                async with httpx.AsyncClient(base_url=tenant.base_url, timeout=30) as anonymous:
                    response = await anonymous.post(
                        "/api/v1/auth/runtime/exchange", json={"token": f"qa:{tenant.db}:{user}"}
                    )
                    response.raise_for_status()
                    token = _runtime_tokens[(tenant.db, user)] = response.json()["accessToken"]
        headers = {"Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(base_url=tenant.base_url, headers=headers, timeout=180)


async def issued_runtime_snapshot(lab: Lab, tenant: Tenant, issued: dict[str, Any]) -> asyncpg.Record:
    """The server-side snapshot of an exchanged session.

    The client projection omits the principal and ``budgetContext``; the session's
    persisted snapshot holds the canonical principal and the full context that every
    authenticated request loads.
    """
    conn = await lab.db(tenant)
    try:
        snapshot = await conn.fetchrow(
            "SELECT principal_id, context_document FROM runtime_session_snapshots WHERE id=$1",
            uuid.UUID(issued["scopedContext"]["policySnapshotId"]),
        )
    finally:
        await conn.close()
    if snapshot is None:
        raise RuntimeError("The exchanged runtime session has no persisted snapshot")
    return snapshot


async def agent_id(lab: Lab, tenant: Tenant) -> str:
    conn = await lab.db(tenant)
    try:
        value = await conn.fetchval("SELECT id FROM agents WHERE name=$1", lab.agent_name)
        if not isinstance(value, str) or not value:
            raise RuntimeError("Canonical bootstrap did not create the configured lab agent")
        return value
    finally:
        await conn.close()


def shed_retry_after(status: int | None, headers: httpx.Headers, body: str) -> float | None:
    """Core's retryable database-capacity shedding: a ``database_busy`` 503 and its ``Retry-After``."""
    if status != 503:
        return None
    try:
        code = json.loads(body).get("code")
    except ValueError:
        return None
    return float(headers["Retry-After"]) if code == "database_busy" else None


async def post_shed_aware(api: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
    """POST like a real client, retrying only ``database_busy`` 503s after their ``Retry-After``.

    Retries stop after ``SHED_RETRY_SECONDS``. Callers that create billable work pass an
    idempotency key, which every retry reuses.
    """
    deadline = time.monotonic() + SHED_RETRY_SECONDS
    while True:
        response = await api.post(url, **kwargs)
        retry_after = shed_retry_after(response.status_code, response.headers, response.text)
        if retry_after is None or time.monotonic() + retry_after > deadline:
            return response
        await asyncio.sleep(retry_after)


async def start_run(lab: Lab, tenant: Tenant, user: str, questions: list[str], models: tuple[str, ...]) -> str:
    async with await client(tenant, user) as api:
        question_set = await post_shed_aware(
            api,
            "/api/v1/evals/question-sets",
            json={
                "name": f"budget lab {uuid.uuid4().hex[:8]}",
                "questions": [{"turns": [{"question": q, "expected_answer": "42"}]} for q in questions],
            },
        )
        question_set.raise_for_status()
        run = await post_shed_aware(
            api,
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": await agent_id(lab, tenant),
                "candidates": [{"model_id": model, "reasoning": {"mode": "omitted"}} for model in models],
            },
        )
        run.raise_for_status()
        return run.json()["id"]


async def wait_run(tenant: Tenant, user: str, run_id: str, *, timeout: float = 600) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    async with await client(tenant, user) as api:
        while True:
            run = (await api.get(f"/api/v1/evals/runs/{run_id}")).json()
            if run["status"] in TERMINAL_RUN:
                report = (await api.get(f"/api/v1/evals/runs/{run_id}/report")).json()
                return {"run": run, "report": report}
            if time.monotonic() > deadline:
                raise TimeoutError(f"run {run_id} did not finish: {run['status']}")
            await asyncio.sleep(2)


def run_conversations(run: dict[str, Any]) -> list[str]:
    ids = []
    for question in run["questions"]:
        for attempt in question["candidate_attempts"]:
            ids.append(attempt["conversation_id"])
            ids.extend(judge["conversation_id"] for judge in attempt["judge_attempts"])
    return [conversation for conversation in ids if conversation]


def attempt_outcomes(run: dict[str, Any]) -> Counter:
    outcomes: Counter = Counter()
    for question in run["questions"]:
        for attempt in question["candidate_attempts"]:
            outcomes[("candidate", attempt["status"], attempt["error_category"])] += 1
            for judge in attempt["judge_attempts"]:
                outcomes[("judge", judge["status"], judge["error_category"])] += 1
    return outcomes


# --------------------------------------------------------------------------- Ledger + Redis
@dataclass(frozen=True)
class Funder:
    fence: FunderFence
    tenant: Tenant


async def funder(lab: Lab, tenant: Tenant) -> Funder:
    conn = await lab.db(tenant)
    try:
        rows = await conn.fetch(
            """SELECT * FROM funder_authorities WHERE tenant_name=$1 AND status='active' AND period_start=$2
               AND unscoped_provider=$3""",
            tenant.db,
            datetime.now(timezone.utc).date().replace(day=1),
            tenant.budget_provider,
        )
    finally:
        await conn.close()
    if len(rows) != 1:
        raise RuntimeError(f"{tenant.key}: expected exactly one active funder, found {len(rows)}")
    row = rows[0]
    fence = FunderFence(
        TenantShardIdentity(environment=row["environment"], tenant_shard_key=row["shard_key"]),
        row["subject_key"],
        row["period_start"],
        row["generation"],
        row["policy_digest"],
        row["cap_usd"],
    )
    return Funder(fence=fence, tenant=tenant)


async def funder_counts(lab: Lab, target: Funder) -> dict[str, Decimal]:
    state = await FunderRedisAuthority(lab.redis).read(target.fence)
    return {
        "cap": state.fence.cap_usd,
        "settled": state.settled_usd,
        "reserved": state.reserved_usd,
        "active": Decimal(state.active_attempts),
    }


async def user_counts(lab: Lab, target: Funder, user_id: str) -> dict[str, Decimal]:
    counter = UserCounter(target.fence.shard, target.fence.period_start, user_id)
    _, settled, reserved = await UserRedisCounter(lab.redis).read(counter)
    return {"settled": settled, "reserved": reserved}


async def wait_delivered(lab: Lab, tenant: Tenant, *, timeout: float = DELIVERY_TIMEOUT_SECONDS) -> None:
    """Delivery runs on the worker's one-minute lane; wait until every outcome is applied."""
    deadline = time.monotonic() + timeout
    conn = await lab.db(tenant)
    try:
        while True:
            # Same predicate as the delivery lane: events at or below a rebuild's replay
            # cutoff are already folded into the rebuilt generation.
            pending = await conn.fetchval(
                """SELECT count(*) FROM funder_delivery_events e JOIN funder_attempt_bindings b USING (attempt_id)
                   JOIN funder_authorities a USING (subject_key, period_start)
                   WHERE e.delivered_generation IS NULL AND e.sequence > a.replay_cutoff"""
            )
            if pending == 0:
                return
            if time.monotonic() > deadline:
                lab.check(False, f"{tenant.key}: {pending} funder outcomes still undelivered after {timeout}s")
                return
            await asyncio.sleep(3)
    finally:
        await conn.close()


async def ledger_equality(lab: Lab, target: Funder, *, label: str) -> dict[str, Any]:
    """Redis settled == sum of settled usage; Redis reserved == ceilings of unresolved attempts."""
    conn = await lab.db(target.tenant)
    try:
        settled_usage = await conn.fetchval(
            """SELECT coalesce(sum(u.total_cost_usd), 0) FROM llm_usage_events u
               JOIN funder_attempt_bindings b ON b.attempt_id = u.provider_attempt_id
               WHERE b.subject_key=$1 AND b.period_start=$2""",
            target.fence.subject_key,
            target.fence.period_start,
        )
        unresolved = await conn.fetchrow(
            """SELECT count(*) AS n, coalesce(sum(p.reserved_ceiling_usd), 0) AS held
               FROM provider_attempt_evidence p JOIN funder_attempt_bindings b USING (attempt_id)
               JOIN funder_authorities a ON a.subject_key=b.subject_key AND a.period_start=b.period_start
               WHERE b.subject_key=$1 AND b.period_start=$2 AND b.generation=a.generation
                 AND p.phase IN ('dispatchable', 'unknown')""",
            target.fence.subject_key,
            target.fence.period_start,
        )
        duplicate_keys = await conn.fetchval(
            """SELECT count(*) FROM (SELECT usage_event_key FROM llm_usage_events
               WHERE usage_event_key IS NOT NULL GROUP BY usage_event_key HAVING count(*) > 1) d"""
        )
        double_settled = await conn.fetchval(
            """SELECT count(*) FROM (SELECT attempt_id FROM funder_delivery_events
               WHERE kind='settle' GROUP BY attempt_id HAVING count(*) > 1) d"""
        )
    finally:
        await conn.close()
    if unresolved is None:
        raise RuntimeError("The unresolved-attempt aggregate did not return its row")
    counts = await funder_counts(lab, target)
    tenant = target.tenant.key
    lab.check(
        counts["settled"] == settled_usage,
        f"{label}/{tenant}: Redis settled {counts['settled']} != ledger settled usage {settled_usage}",
    )
    lab.check(
        counts["reserved"] == unresolved["held"],
        f"{label}/{tenant}: Redis reserved {counts['reserved']} != ceilings of {unresolved['n']} unresolved "
        f"attempts {unresolved['held']}",
    )
    lab.check(
        counts["active"] == unresolved["n"], f"{label}/{tenant}: Redis active {counts['active']} != {unresolved['n']}"
    )
    lab.check(duplicate_keys == 0, f"{label}/{tenant}: {duplicate_keys} usage_event_key values settled twice")
    lab.check(double_settled == 0, f"{label}/{tenant}: {double_settled} attempts carry two settle outcomes")
    return {**{k: str(v) for k, v in counts.items()}, "unresolved_attempts": unresolved["n"]}


def fake_requests(lab: Lab) -> list[dict[str, Any]]:
    if not lab.fake_log.exists():
        return []
    return [json.loads(line) for line in lab.fake_log.read_text().splitlines() if line.strip()]


def expected_charge(row: asyncpg.Record, usage: dict[str, int]) -> Decimal:
    """Check provider quantities against the actual immutable, pre-I/O rate receipt."""
    snapshot = AttemptPriceSnapshot.from_payload(json.loads(row["price_snapshot"]))
    if snapshot.digest != row["price_snapshot_digest"]:
        raise RuntimeError("Usage price snapshot does not match its persisted digest")
    lines = [
        BillableLineItem(
            meter=value["meter"],
            quantity=Decimal(value["quantity"]),
            unit=value["unit"],
            unit_size=Decimal(value["unit_size"]),
            unit_price=Decimal(value["unit_price"]),
            amount=Decimal(value["amount"]),
            rate_entry_id=value["rate_entry_id"],
            dimensions=value["dimensions"],
        )
        for value in json.loads(row["billable_line_items"])
    ]
    if not lines or any(not snapshot.contains_charge_line(line) for line in lines):
        raise RuntimeError("Settled billable lines are not covered by the attempt's captured rate receipt")
    for meter in ("input_tokens", "output_tokens"):
        if sum((line.quantity for line in lines if line.meter == meter), Decimal(0)) != usage[meter]:
            raise RuntimeError("Settled billable quantities differ from the actual controlled-provider usage")
    if any(line.quantity != 0 and line.meter not in {"input_tokens", "output_tokens"} for line in lines):
        raise RuntimeError("Controlled uncached text response has an unexpected billable meter")
    return sum((line.amount for line in lines), Decimal(0))


async def usage_since(lab: Lab, tenant: Tenant, since: datetime) -> list[asyncpg.Record]:
    conn = await lab.db(tenant)
    try:
        return await conn.fetch(
            """SELECT u.*, p.evidence #>> '{dispatch_evidence,provider_request_id}' AS provider_request_id,
                      p.reserved_ceiling_usd, p.phase AS attempt_phase
               FROM llm_usage_events u LEFT JOIN provider_attempt_evidence p ON p.attempt_id=u.provider_attempt_id
               WHERE u.created_at >= $1 ORDER BY u.created_at""",
            since,
        )
    finally:
        await conn.close()


async def attempts_since(lab: Lab, tenant: Tenant, since: datetime) -> list[asyncpg.Record]:
    conn = await lab.db(tenant)
    try:
        return await conn.fetch(
            """SELECT attempt_id, phase, provider, model_name, budget_provider, budget_subject_key,
                      reserved_ceiling_usd, evidence #>> '{dispatch_evidence,provider_request_id}' AS request_id,
                      evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
                      evidence #>> '{dispatch_evidence,funding,principal_type}' AS principal_type
               FROM provider_attempt_evidence WHERE created_at >= $1""",
            since,
        )
    finally:
        await conn.close()


def check_settlement_against_provider(
    lab: Lab, tenant: Tenant, usage_rows: list[asyncpg.Record], requests: list[dict[str, Any]], label: str
) -> Decimal:
    """Each settled charge equals the provider's returned usage priced at the rate card.

    Core sends a correlation id only to providers that document one
    (``attach_provider_request_correlation``); Anthropic has none. A settled row for
    such a provider consumes one distinct answered, uncorrelated request with the
    tenant's credential and the same model, so no provider request backs two charges.
    """
    by_request = {r["request_id"]: r for r in requests if r.get("request_id")}
    uncorrelated: dict[str, list[dict[str, Any]]] = {}
    for request in requests:
        if not request.get("request_id") and request.get("usage") and request.get("credential") in tenant.credentials:
            uncorrelated.setdefault(request["model"], []).append(request)
    total = Decimal(0)
    for row in usage_rows:
        lab.check(row["success"] is True, f"{label}/{tenant.key}: usage {row['usage_event_key']} is not a success")
        lab.check(row["charge_source"] == "rate_card", f"{label}/{tenant.key}: charge_source {row['charge_source']}")
        lab.check(
            row["budget_provider"] == tenant.budget_provider,
            f"{label}/{tenant.key}: usage budget_provider {row['budget_provider']} != {tenant.budget_provider}",
        )
        if row["provider_request_id"]:
            request = by_request.get(row["provider_request_id"])
        elif attach_provider_request_correlation({}, row["model_name"]) is None:
            candidates = uncorrelated.get(row["model_name"].split("/", 1)[-1], [])
            request = candidates.pop(0) if candidates else None
        else:
            lab.check(False, f"{label}/{tenant.key}: {row['model_name']} usage lacks its provider correlation id")
            continue
        if request is not None:
            lab.check(
                (row["input_tokens"], row["output_tokens"])
                == (request["usage"]["input_tokens"], request["usage"]["output_tokens"]),
                f"{label}/{tenant.key}: tokens {row['input_tokens']}/{row['output_tokens']} differ from provider "
                f"usage {request['usage']}",
            )
            lab.check(
                request["credential"] in tenant.credentials,
                f"{label}/{tenant.key}: request used credential {request['credential']!r}",
            )
            usage = request["usage"]
        else:
            lab.check(False, f"{label}/{tenant.key}: settled usage has no correlated controlled-provider request")
            continue
        expected = expected_charge(row, usage)
        lab.check(
            row["total_cost_usd"] == expected,
            f"{label}/{tenant.key}: {row['model_name']} charge {row['total_cost_usd']} != usage x rate card {expected}",
        )
        total += row["total_cost_usd"]
    return total


# --------------------------------------------------------------------------- Scenarios
MATRIX_QUESTIONS = ["[tool] What is 6 times 7?", "What is the answer to everything?"]


async def matrix_tenant(lab: Lab, tenant: Tenant) -> dict[str, Any]:
    user = f"matrix-{tenant.key}-{uuid.uuid4().hex[:6]}"
    target = await funder(lab, tenant)
    before_counts = await funder_counts(lab, target)
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    run_id = await start_run(lab, tenant, user, MATRIX_QUESTIONS, lab.models)
    result = await wait_run(tenant, user, run_id)
    await wait_delivered(lab, tenant)
    run, report = result["run"], result["report"]
    outcomes = attempt_outcomes(run)
    lab.check(
        run["status"] == "completed"
        and set(outcomes) == {("candidate", "completed", None), ("judge", "completed", None)},
        f"matrix/{tenant.key}: run {run_id} {run['status']} outcomes {dict(outcomes)}",
    )
    requests = fake_requests(lab)[before_requests:]
    usage_rows = await usage_since(lab, tenant, since)
    attempts = await attempts_since(lab, tenant, since)
    conversations = set(run_conversations(run))
    run_usage = [row for row in usage_rows if row["conversation_id"] in conversations]
    lab.check(
        len(run_usage) == len(usage_rows),
        f"matrix/{tenant.key}: {len(usage_rows) - len(run_usage)} usage rows outside the run",
    )
    for attempt in attempts:
        lab.check(
            attempt["phase"] == "settled", f"matrix/{tenant.key}: attempt {attempt['attempt_id']} {attempt['phase']}"
        )
        lab.check(
            attempt["budget_provider"] == tenant.budget_provider
            and attempt["budget_subject_key"] == target.fence.subject_key,
            f"matrix/{tenant.key}: attempt funder {attempt['budget_provider']}/{attempt['budget_subject_key']}",
        )
        attempt_state = await lab.redis.hmget(
            target.fence.attempt_key(attempt["attempt_id"]), "ceiling", "phase", "charge"
        )
        lab.check(
            attempt_state[0] == str(int(attempt["reserved_ceiling_usd"] * SCALE)) and attempt_state[1] == "settled",
            f"matrix/{tenant.key}: Redis attempt {attempt['attempt_id']} {attempt_state}",
        )
    tenant_requests = [r for r in requests if r.get("credential") in tenant.credentials]
    lab.check(
        len(tenant_requests) == len(requests) == len(run_usage) == len(attempts),
        f"matrix/{tenant.key}: provider requests {len(requests)} (tenant credentials {len(tenant_requests)}), "
        f"usage rows {len(run_usage)}, attempts {len(attempts)}",
    )
    charged = check_settlement_against_provider(lab, tenant, run_usage, requests, "matrix")
    after_counts = await funder_counts(lab, target)
    lab.check(
        after_counts["settled"] - before_counts["settled"] == charged,
        f"matrix/{tenant.key}: funder settled moved {after_counts['settled'] - before_counts['settled']} != {charged}",
    )
    lab.check(
        after_counts["reserved"] == before_counts["reserved"],
        f"matrix/{tenant.key}: holds not released {before_counts['reserved']} -> {after_counts['reserved']}",
    )
    headroom_before = before_counts["cap"] - before_counts["settled"] - before_counts["reserved"]
    headroom_after = after_counts["cap"] - after_counts["settled"] - after_counts["reserved"]
    lab.check(
        headroom_before - headroom_after == charged,
        f"matrix/{tenant.key}: headroom moved {headroom_before - headroom_after} != charge {charged}",
    )
    user_ids = {attempt["user_id"] for attempt in attempts}
    lab.check(len(user_ids) == 1, f"matrix/{tenant.key}: attempts funded by users {user_ids}")
    user_delta = None
    if tenant.user_caps:
        # The run's user counter must have moved by exactly the run's charge.
        user_now = await user_counts(lab, target, next(iter(user_ids)))
        user_delta = user_now
        lab.check(user_now["settled"] == charged and user_now["reserved"] == 0, f"matrix/{tenant.key}: user {user_now}")
    total_cost = report["total_cost"]
    lab.check(
        total_cost["status"] == "available" and Decimal(str(total_cost["value"])) == charged,
        f"matrix/{tenant.key}: report total_cost {total_cost} != usage sum {charged}",
    )
    return {
        "tenant": tenant.key,
        "run_id": run_id,
        "status": run["status"],
        "outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "provider_requests": len(requests),
        "credentials": sorted(Counter(r["credential"] for r in requests).items()),
        "usage_rows": len(run_usage),
        "charged_usd": str(charged),
        "report_total_cost": total_cost,
        "funder_before": {k: str(v) for k, v in before_counts.items()},
        "funder_after": {k: str(v) for k, v in after_counts.items()},
        "user_after": {k: str(v) for k, v in user_delta.items()} if user_delta else None,
        "budget_provider": tenant.budget_provider,
        "ledger": await ledger_equality(lab, target, label="matrix"),
    }


async def scenario_matrix(lab: Lab) -> dict[str, Any]:
    return {"matrix": [await matrix_tenant(lab, tenant) for tenant in lab.tenants.values()]}


async def usage_report_equality(lab: Lab, target: Funder) -> dict[str, Any]:
    """The admin cost report agrees with the ledger and with live admission state."""
    tenant = target.tenant
    async with await client(tenant, "lab-admin") as api:
        response = await api.get("/api/v1/admin/budget/usage")
    lab.check(response.status_code == 200, f"report/{tenant.key}: {response.status_code} {response.text[:200]}")
    report = response.json()
    totals = [row for row in report["rollups"] if row["rollup_schema"] == "total"]
    # An empty ledger has no rollup at all; every caller drives traffic before reconciling.
    if not lab.check(len(totals) == 1, f"report/{tenant.key}: {len(totals)} total rollups in {report['rollups']}"):
        return {"rollups": report["rollups"]}
    total = totals[0]
    conn = await lab.db(tenant)
    try:
        ledger = await conn.fetchrow(
            "SELECT coalesce(sum(total_cost_usd), 0) AS cost, count(*) AS n FROM llm_usage_events"
        )
    finally:
        await conn.close()
    if ledger is None:
        raise RuntimeError("The usage-ledger aggregate did not return its row")
    counts = await funder_counts(lab, target)
    primary = report["primary_budget"]
    lab.check(
        Decimal(total["cost_usd_exact"]) == ledger["cost"] and total["requests"] == ledger["n"],
        f"report/{tenant.key}: rollup {total['cost_usd_exact']}/{total['requests']} "
        f"!= ledger {ledger['cost']}/{ledger['n']}",
    )
    lab.check(
        Decimal(primary["committed_cost_usd_exact"]) == counts["settled"]
        and Decimal(primary["unsettled_reserved_usd_exact"]) == counts["reserved"],
        f"report/{tenant.key}: primary {primary['committed_cost_usd_exact']}/{primary['unsettled_reserved_usd_exact']} "
        f"!= Redis {counts['settled']}/{counts['reserved']}",
    )
    return {"rollup_cost": total["cost_usd_exact"], "requests": total["requests"], "primary": primary}


async def scenario_ledger(lab: Lab) -> dict[str, Any]:
    """Each accounting run owns a fresh stack, so settle real traffic before reconciling it."""
    from scripts.manual.budget_load.load import direct_call

    results = {}
    for tenant in lab.tenants.values():
        for index, model in enumerate(lab.models):
            response = await direct_call(
                tenant, f"ledger-{tenant.key}", f"ledger {model}", stream=bool(index % 2), model=model
            )
            lab.check(response["status"] == 200, f"ledger/{tenant.key}: {model} HTTP status {response['status']}")
        await wait_delivered(lab, tenant)
        target = await funder(lab, tenant)
        results[tenant.key] = {
            "ledger": await ledger_equality(lab, target, label="ledger"),
            "report": await usage_report_equality(lab, target),
        }
    return results


async def scenario_funder_lost(lab: Lab, tenant_key: str) -> dict[str, Any]:
    """Require zero dispatch while unavailable; distinguish a real recovery that wins the race."""
    tenant = lab.tenants[tenant_key]
    user = f"lost-{tenant.key}-{uuid.uuid4().hex[:6]}"
    target = await funder(lab, tenant)
    before_counts = await funder_counts(lab, target)
    if tenant.auth == "dev":
        user_id = local_dev_principal_ref(subject=user).user_id
    else:
        async with httpx.AsyncClient(base_url=tenant.base_url, timeout=30, trust_env=False) as api:
            exchange = await api.post("/api/v1/auth/runtime/exchange", json={"token": f"qa:{tenant.db}:{user}"})
            exchange.raise_for_status()
            issued = exchange.json()
        session = await issued_runtime_snapshot(lab, tenant, issued)
        user_id = parse_canonical_principal_id(session["principal_id"]).user_id
        _runtime_tokens[(tenant.db, user)] = issued["accessToken"]
    before_user = await user_counts(lab, target, user_id)
    snapshot = await lab.redis.hgetall(target.fence.state_key)
    if not snapshot:
        raise RuntimeError("Owned funder state disappeared before the scoped loss injection")
    await lab.redis.delete(target.fence.state_key)
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    run_id = await start_run(lab, tenant, user, MATRIX_QUESTIONS, lab.models)
    result = await wait_run(tenant, user, run_id)
    requests = fake_requests(lab)[before_requests:]
    attempts = await attempts_since(lab, tenant, since)
    usage_rows = await usage_since(lab, tenant, since)
    outcomes = attempt_outcomes(result["run"])
    if requests:
        # The real reconciliation worker remains running. Its legitimate recovery
        # may finish before this queued evaluation reaches admission. Do not turn
        # that scheduling outcome into a product failure or a false zero-effect PASS.
        conn = await lab.db(tenant)
        try:
            bindings = await conn.fetch(
                """SELECT p.attempt_id, p.evidence #>> '{dispatch_evidence,provider_request_id}' AS request_id,
                          b.generation, r.completed_at AS recovery_completed_at
                   FROM provider_attempt_evidence p
                   LEFT JOIN funder_attempt_bindings b USING(attempt_id)
                   LEFT JOIN funder_rebuild_runs r ON r.subject_key=b.subject_key
                       AND r.period_start=b.period_start AND r.generation=b.generation
                   WHERE p.created_at >= $1""",
                since,
            )
        finally:
            await conn.close()
        by_request = {row["request_id"]: row for row in bindings if row["request_id"] is not None}
        recovery_proven = True
        for request in requests:
            binding = by_request.get(request.get("request_id"))
            if binding is None:
                recovery_proven = False
                continue
            if binding["generation"] == target.fence.generation:
                recovery_proven = False
                lab.check(False, "funder_lost: a new provider dispatch used the deleted authority generation")
            completed = binding["recovery_completed_at"]
            if completed is None or completed > datetime.fromtimestamp(request["t"], timezone.utc):
                recovery_proven = False
        return {
            "verification_status": "unverified",
            "reason": (
                "Canonical recovery raced admission; the unavailable-state frontier was not isolated"
                if recovery_proven
                else "The unavailable-state frontier and recovery ordering could not be established"
            ),
            "trusted_recovery_before_dispatch": recovery_proven,
            "deleted_generation": str(target.fence.generation),
            "provider_requests": len(requests),
            "run_id": run_id,
            "bindings": [dict(row) for row in bindings],
            "actual_run_status": result["run"]["status"],
            "report_total_cost": result["report"]["total_cost"],
        }
    lab.check(not requests, f"funder_lost/{tenant.key}: {len(requests)} provider requests were dispatched")
    lab.check(not usage_rows, f"funder_lost/{tenant.key}: {len(usage_rows)} usage rows recorded")
    lab.check(
        {a["phase"] for a in attempts} <= {"rejected"},
        f"funder_lost/{tenant.key}: attempt phases {Counter(a['phase'] for a in attempts)}",
    )
    # Evidence proves nothing was dispatched, so the attempts are known failures with a known $0.
    lab.check(
        set(outcomes) == {("candidate", "failed", "budget_enforcement"), ("judge", "not_run", None)},
        f"funder_lost/{tenant.key}: outcomes {dict(outcomes)}",
    )
    report_cost = result["report"]["total_cost"]
    lab.check(
        report_cost["status"] == "available" and report_cost["value"] == 0,
        f"funder_lost/{tenant.key}: report shows provably-unspent run as {report_cost}",
    )
    # Each rejection reaches the funder and user counters through the worker's delivery
    # lane, which cannot apply it until the worker's recovery restores the deleted state.
    # A completed rebuild keeps its lease until the deadline, so when the worker enrolled
    # this pool by rebuild (instead of the lab's first-use prepare) recovery waits for it.
    conn = await lab.db(tenant)
    try:
        remaining_lease = await conn.fetchval(
            """SELECT greatest(0, coalesce(EXTRACT(EPOCH FROM lease_until-clock_timestamp()), 0))::float
               FROM funder_authorities WHERE tenant_name=$1 AND subject_key=$2 AND period_start=$3""",
            tenant.db,
            target.fence.subject_key,
            target.fence.period_start,
        )
    finally:
        await conn.close()
    deadline = time.monotonic() + remaining_lease + DELIVERY_TIMEOUT_SECONDS
    while not (restored_by_worker := await lab.redis.exists(target.fence.state_key)) and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(3)
    after_counts = after_user = None
    if restored_by_worker:
        await wait_delivered(lab, tenant)
        after_counts = await funder_counts(lab, await funder(lab, tenant))
        after_user = await user_counts(lab, target, user_id)
        lab.check(before_counts == after_counts, "funder_lost: restored funder balances changed without dispatch")
        lab.check(before_user == after_user, "funder_lost: requesting user balances changed without dispatch")
    return {
        "verification_status": "verified" if restored_by_worker else "unverified",
        "reason": None if restored_by_worker else "The worker did not restore the funder state for comparison",
        "funder_before": before_counts,
        "funder_after": after_counts,
        "user_before": before_user,
        "user_after": after_user,
        "tenant": tenant.key,
        "run_id": run_id,
        "outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "provider_requests": len(requests),
        "attempt_phases": dict(Counter(a["phase"] for a in attempts)),
        "report_total_cost": result["report"]["total_cost"],
        "state_restored_by_worker": bool(restored_by_worker),
        "rebuild_lease_seconds_at_wait": remaining_lease,
        "deleted_state": snapshot,
    }


@dataclass
class OwnedProcess:
    """One fixed child command created by this disposable lab."""

    command: tuple[str, ...]
    environment: dict[str, str]
    log_path: Path
    process: subprocess.Popen | None = None
    forced_cleanup: bool = False

    def start(self) -> subprocess.Popen:
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("Owned child is already running")
        with self.log_path.open("ab") as log:
            self.process = subprocess.Popen(self.command, env=self.environment, stdout=log, stderr=subprocess.STDOUT)
        return self.process

    async def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, timeout=45)
            except subprocess.TimeoutExpired:
                self.forced_cleanup = True
                self.process.kill()
                await asyncio.to_thread(self.process.wait, timeout=15)


def owned_environment(tenants: tuple[str, ...], *, qa: bool) -> dict[str, str]:
    """No shell, host credentials, dotenv, provider proxy, or caller-selected target."""
    environment = {
        "PATH": str(Path(sys.executable).parent) + ":/usr/local/bin:/usr/bin:/bin",
        "BUDGET_ACCOUNTING_INTERNAL_NETWORK": "true",
        "HOME": "/tmp",  # nosec B108: the lab container's own scratch home
        "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
        "PYTHON_DOTENV_DISABLED": "1",
        "ENVIRONMENT": "development",
        "LOCAL_DEVELOPMENT": "true",
        "DEV_AUTH_BYPASS": "true",
        "DEV_TENANT_NAME": tenants[0],
        "DATABASE_URL": "postgresql+asyncpg://postgres:postgres@postgres:5432/postgres",
        "POSTGRES_HOST": "postgres",
        "POSTGRES_PORT": "5432",
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": "postgres",
        "DB_PGBOUNCER_MODE": "false",
        "TENANT_NAMES": ",".join(tenants),
        "REDIS_URL": "redis://redis:6379/0",
        "OPENAI_BASE_URL": "http://127.0.0.1:18621/v1",
        "ANTHROPIC_API_BASE": "http://127.0.0.1:18621",
        "OPENAI_API_KEY": "budget-lab-qa" if qa else "budget-lab-core",
        "ANTHROPIC_API_KEY": "budget-lab-qa" if qa else "budget-lab-core",
        "FAKE_LLM_LOG": "/evidence/provider.jsonl",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "DD_TRACE_ENABLED": "false",
        "NO_PROXY": "*",
        "MCP_TOKEN_REFRESH_WORKER_ENABLED": "false",
        "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED": "false",
        "ENCRYPTION_KEY": _ENCRYPTION_KEY,
        "AGENTFLOW_RUNTIME_SESSION_SECRET": _SESSION_SECRET,
        "AGENTFLOW_RUNTIME_SESSION_ISSUER": "budget-lab",
        "AGENTFLOW_RUNTIME_SESSION_AUDIENCE": "budget-lab",
        "AGENTFLOW_EXTENSION_MODULES": "tests.fixtures.internal_proxy"
        + (",tests.fixtures.budget_load.qa_funder_extension" if qa else ""),
        "AGENTFLOW_RUNTIME_AUTH_PROVIDER": "qa-funder" if qa else "default",
        "AGENTFLOW_RUNTIME_SESSION_SCOPES": "agentflow:conversations agentflow:agent:chat agentflow:admin",
    }
    return environment


async def wait_ready(child: OwnedProcess, port: int) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    async with httpx.AsyncClient(trust_env=False, timeout=2) as api:
        while time.monotonic() < deadline:
            if child.process is None or child.process.poll() is not None:
                raise RuntimeError(f"Owned child exited; inspect {child.log_path.name}")
            try:
                response = await api.get(f"http://127.0.0.1:{port}/health")
                if response.status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(1)
    raise TimeoutError(f"Owned child health deadline exceeded: {child.log_path.name}")


async def prepare_tenants() -> None:
    from agentflow_core.database.tenant_provisioning import TenantProvisioner
    from agentflow_core.extensions.loader import load_extensions

    if (
        os.environ.get("BUDGET_ACCOUNTING_INTERNAL_NETWORK") != "true"
        or os.environ.get("DATABASE_URL") != "postgresql+asyncpg://postgres:postgres@postgres:5432/postgres"
        or os.environ.get("REDIS_URL") != "redis://redis:6379/0"
    ):
        raise RuntimeError("Provisioning requires this runner's fixed disposable storage profile")
    manifest = json.loads(Path("/evidence/ownership.json").read_text())
    load_extensions(tuple(filter(None, os.environ.get("AGENTFLOW_EXTENSION_MODULES", "").split(","))))
    tenants = os.environ["TENANT_NAMES"].split(",")
    if not set(tenants) <= set(manifest["tenants"].values()):
        raise RuntimeError("Provisioning tenant is not owned by this accounting run")
    if not tenants or any(not re.fullmatch(r"budget_lab_[a-f0-9]{12}_(core|byo|qa)", name) for name in tenants):
        raise RuntimeError("Refusing non-lab tenant provisioning")
    provisioner = TenantProvisioner()
    for tenant in tenants:
        result = await provisioner.provision_tenant(tenant, provision_s3_bucket=False)
        if result["errors"] or not result["database_created"] or not result["data_seeded"]:
            raise RuntimeError("Canonical lab tenant provisioning did not complete")


async def smoke(lab: Lab) -> dict[str, Any]:
    from scripts.manual.budget_load.load import direct_call

    tenant = lab.tenants["core"]
    before = len(fake_requests(lab))
    response = await direct_call(tenant, "smoke-user", "What is six times seven?", stream=False)
    lab.check(response["status"] == 200, f"smoke: actual LLM HTTP status {response['status']}")
    await wait_delivered(lab, tenant)
    requests = fake_requests(lab)[before:]
    lab.check(len(requests) == 1 and requests[0]["mode"] == "answer", "smoke: expected exactly one provider answer")
    target = await funder(lab, tenant)
    return {
        "http_status": response["status"],
        "provider_requests": len(requests),
        "ledger": await ledger_equality(lab, target, label="smoke"),
        "report": await usage_report_equality(lab, target),
    }


async def withdrawn(lab: Lab, children: list[OwnedProcess]) -> dict[str, Any]:
    from scripts.manual.budget_load.load import direct_call

    tenant = lab.tenants["qa"]
    baseline = await direct_call(tenant, "withdrawn-user", "What is the answer?", stream=False)
    if baseline["status"] != 200:
        raise RuntimeError("The actual extension-funded baseline did not succeed")
    await wait_delivered(lab, tenant)
    target = await funder(lab, tenant)
    before = await funder_counts(lab, target)
    request_start = len(fake_requests(lab))
    async with await client(tenant, "withdrawn-user") as api:
        original_response = await api.get("/api/v1/admin/budget")
        original_response.raise_for_status()
        original_budget = original_response.json()
    # Preserve the exchanged runtime token and its saved funding context. Only this
    # driver's QA composition is replaced; no new core-default session is substituted.
    for child in children:
        if child.log_path.name not in {"runtime-web.log", "runtime-worker.log"}:
            continue
        await child.stop()
        child.environment["AGENTFLOW_EXTENSION_MODULES"] = (
            "tests.fixtures.internal_proxy,tests.fixtures.budget_load.qa_funder_withdrawn_extension"
        )
        child.start()
        port = 18622 if child.log_path.name == "runtime-web.log" else 18624
        await wait_ready(child, port)
    # Reuse the cached original JWT against a read-only authenticated consumer.
    # A newly exchanged token cannot prove retention of the earlier signed context.
    async with await client(tenant, "withdrawn-user") as api:
        retained_response = await api.get("/api/v1/admin/budget")
        retained_response.raise_for_status()
        retained_budget = retained_response.json()
    original_primary = original_budget["primary_budget"]
    retained_primary = retained_budget["primary_budget"]
    retained_identity = (
        original_primary["subject"] == retained_primary["subject"]
        and retained_primary["subject"]["provider"] == tenant.budget_provider
        and original_budget["policy_id"] == retained_budget["policy_id"]
    )
    retained_balances = (
        Decimal(retained_primary["committed_cost_usd_exact"]) == before["settled"]
        and Decimal(retained_primary["unsettled_reserved_usd_exact"]) == before["reserved"]
    )
    lab.check(retained_identity and retained_balances, "withdrawn: original signed context lost its owned authority")
    # Exercise the refusal the current owner actually promises: a NEW context
    # resolving to default must not reset this tenant's previously owned QA pool.
    async with httpx.AsyncClient(base_url=tenant.base_url, timeout=30, trust_env=False) as api:
        exchange = await api.post("/api/v1/auth/runtime/exchange", json={"token": f"qa:{tenant.db}:withdrawn-user"})
        exchange.raise_for_status()
        body = exchange.json()
        session = await issued_runtime_snapshot(lab, tenant, body)
        if json.loads(session["context_document"])["runtime"]["budgetContext"]["provider"] != "default":
            raise RuntimeError("Withdrawn composition did not resolve the current core context")
        response = await api.post(
            "/api/v1/llm/chat",
            headers={"Authorization": f"Bearer {body['accessToken']}"},
            json={
                "messages": [{"role": "user", "content": "What is the answer after withdrawal?"}],
                "model": "openai/gpt-5.4-mini",
                "max_tokens": 2000,
                "stream": False,
            },
        )
    lab.check(response.status_code == 503, f"withdrawn: expected unavailable funding, got {response.status_code}")
    lab.check(len(fake_requests(lab)) == request_start, "withdrawn: missing contributor reached the provider")
    after = await funder_counts(lab, target)
    lab.check(before == after, "withdrawn: refused dispatch changed the original funder counters")
    return {
        "http_status": response.status_code,
        "provider_requests": len(fake_requests(lab)) - request_start,
        "prior_signed_context_retained": retained_identity and retained_balances,
        "prior_context_read_status": retained_response.status_code,
        "prior_context_subject": retained_primary["subject"],
        "prior_context_policy_id": retained_budget["policy_id"],
        "new_context_provider": "default",
        "original_funder_unchanged": before == after,
    }


async def run_owned(scenario: str) -> dict[str, Any]:
    suffix = uuid.uuid4().hex[:12]
    evidence = Path("/evidence")
    if not evidence.is_dir() or os.environ.get("BUDGET_ACCOUNTING_INTERNAL_NETWORK") != "true":
        raise RuntimeError("Use scripts/run_budget_lab.sh accounting; an owned internal network is required")
    admin = await asyncpg.connect("postgresql://postgres:postgres@postgres:5432/postgres")
    try:
        existing = await admin.fetchval(
            "SELECT count(*) FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres','budget_lab')"
        )
        if existing != 0:
            raise RuntimeError("Refusing accounting lab on a nonempty database cluster")
    finally:
        await admin.close()
    tenants = {
        key: Tenant(
            key,
            f"budget_lab_{suffix}_{key}",
            f"http://127.0.0.1:{18622 if key == 'qa' else 18620}",
            "runtime" if key == "qa" else "dev",
            "qa-funder" if key == "qa" else "default",
            ("budget-lab-byo",) if key == "byo" else (("budget-lab-qa",) if key == "qa" else ("budget-lab-core",)),
            key != "qa",
        )
        for key in ("core", "byo", "qa")
    }
    lab = Lab(
        "development",
        "redis://redis:6379/0",
        "postgresql://postgres:postgres@postgres:5432",
        evidence / "provider.jsonl",
        tenants,
        ("openai/gpt-5.4-mini", "anthropic/claude-sonnet-4-6"),
        "MainAgent",
    )
    lab.redis = aioredis.from_url(lab.redis_url, decode_responses=True)
    children: list[OwnedProcess] = []
    environments = {
        "dev": owned_environment((tenants["core"].db, tenants["byo"].db), qa=False),
        "runtime": owned_environment((tenants["qa"].db,), qa=True),
    }
    if scenario == "rpm":
        environments["runtime"]["LLM_RATE_LIMIT_RPM_PER_TENANT"] = "10"
    manifest = {
        "scenario": scenario,
        "tenants": {key: tenant.db for key, tenant in tenants.items()},
        "targets": "owned internal PostgreSQL/Redis; provider and HTTP are container loopback",
    }
    (evidence / "ownership.json").write_text(json.dumps(manifest, indent=2))
    try:
        provider = OwnedProcess(
            (
                sys.executable,
                "-m",
                "uvicorn",
                "tests.fixtures.budget_lab.fake_provider:app",
                "--host",
                "127.0.0.1",
                "--port",
                "18621",
            ),
            environments["dev"],
            evidence / "provider.log",
        )
        children.append(provider)
        provider.start()
        await wait_ready(provider, 18621)
        for auth, environment in environments.items():
            preparation = OwnedProcess(
                (sys.executable, "-m", "scripts.manual.budget_load.lab", "prepare"),
                environment,
                evidence / f"{auth}-provision.log",
            )
            children.append(preparation)
            preparing = preparation.start()
            code = await asyncio.to_thread(preparing.wait, timeout=300)
            if code != 0:
                raise RuntimeError(f"Canonical provisioning failed: {preparation.log_path.name}")
            for role, port in (
                ("web", 18620 if auth == "dev" else 18622),
                ("worker", 18623 if auth == "dev" else 18624),
            ):
                child = OwnedProcess(
                    (
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "agentflow_core.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                    ),
                    {**environment, "WORKER_MODE": role},
                    evidence / f"{auth}-{role}.log",
                )
                children.append(child)
                child.start()
                await wait_ready(child, port)
                if role == "worker":
                    lab.workers[auth] = child
        # Preserve actual bootstrap selections while enabling only this lab's providers.
        conn = await lab.db(tenants["byo"])
        try:
            pinned_models = await conn.fetch(
                "SELECT DISTINCT llm_config->>'model' AS model FROM agents "
                "WHERE archived_at IS NULL AND llm_config->>'model' IS NOT NULL"
            )
            # Core also refuses to remove access to a model the workspace defaults name.
            defaults = await conn.fetchrow(
                "SELECT default_council_models, default_image_generation_model, default_decision_model "
                "FROM tenant_config"
            )
        finally:
            await conn.close()
        default_models = [
            *json.loads(defaults["default_council_models"] or "[]"),
            defaults["default_image_generation_model"],
            defaults["default_decision_model"],
        ]
        needed_models = set(lab.models)
        for model in (row["model"] for row in pinned_models):
            if not isinstance(model, str) or not model.startswith(("openai/", "anthropic/")):
                raise RuntimeError("An agent model is outside the lab's provider profile")
            needed_models.add(model)
        # A default from another provider (the seeded Gemini models) cannot block these providers' key setup.
        needed_models.update(model for model in default_models if model and model.startswith(("openai/", "anthropic/")))
        # Real encrypted BYO storage and mode, rather than a fake provider label.
        async with await client(tenants["byo"], "lab-admin") as api:
            for provider_id in ("openai", "anthropic"):
                response = await api.post(
                    "/api/v1/llm/config",
                    json={
                        "provider": provider_id,
                        "api_key": "budget-lab-byo",
                        "pricing_authorization": "standard_list",
                        "allowed_models": sorted(
                            model for model in needed_models if model.startswith(f"{provider_id}/")
                        ),
                    },
                )
                if response.status_code != 200:
                    raise RuntimeError(
                        f"Owned BYO key setup returned {response.status_code}: {redact_text(response.text)[:2048]}"
                    )
            response = await api.put("/api/v1/llm/config/mode", json={"mode": "byo"})
            if response.status_code != 200:
                raise RuntimeError(
                    f"Owned BYO mode setup returned {response.status_code}: {redact_text(response.text)[:2048]}"
                )
        for tenant in tenants.values():
            # Canonical explicit setup of a newly generated pool; never seed ledger or authority rows.
            async with await client(tenant, "lab-admin") as api:
                response = await api.post("/api/v1/admin/budget/prepare")
                response.raise_for_status()
        if scenario == "smoke":
            result = await smoke(lab)
        elif scenario == "matrix":
            result = await scenario_matrix(lab)
        elif scenario == "ledger":
            result = await scenario_ledger(lab)
        elif scenario == "withdrawn":
            result = await withdrawn(lab, children)
        elif scenario == "funder-lost":
            result = await scenario_funder_lost(lab, "qa")
        else:
            from scripts.manual.budget_load import load

            arguments = {
                "load": [],
                "kill": ["core"],
                "rpm": ["qa", "core", "10"],
                "user-cap-eval": ["core"],
            }
            result = await load.run(lab, scenario, arguments[scenario])
        return {
            "result": result,
            "violations": lab.violations,
            "verification_status": result.get("verification_status", "verified"),
        }
    finally:
        errors = []
        for child in reversed(children):
            try:
                await child.stop()
            except Exception as exc:  # noqa: BLE001 - stop all owned processes, then report every real failure
                errors.append(exc)
        try:
            await lab.redis.aclose()
        except Exception as exc:  # noqa: BLE001 - include owned client cleanup failure in the final error group
            errors.append(exc)
        (evidence / "cleanup.json").write_text(
            json.dumps(
                {
                    "processes_stopped": not errors,
                    "forced_cleanup": [child.log_path.name for child in children if child.forced_cleanup],
                    "errors": [type(e).__name__ for e in errors],
                }
            )
        )
        if errors:
            primary = sys.exception()
            if primary is not None:
                raise BaseExceptionGroup("Accounting scenario and owned cleanup failed", [primary, *errors])
            raise ExceptionGroup("Owned accounting lab process cleanup failed", errors)


def main() -> None:
    parser = argparse.ArgumentParser(description="Disposable accounting lab; use scripts/run_budget_lab.sh accounting")
    parser.add_argument(
        "scenario",
        choices=(
            "prepare",
            "smoke",
            "matrix",
            "ledger",
            "load",
            "kill",
            "rpm",
            "user-cap-eval",
            "funder-lost",
            "withdrawn",
        ),
    )
    options = parser.parse_args()
    if options.scenario == "prepare":
        asyncio.run(prepare_tenants())
        return
    started = time.monotonic()
    try:
        output = asyncio.run(run_owned(options.scenario))
    except Exception as exc:  # noqa: BLE001 - retain the actual failure and re-raise without retries
        if Path("/evidence").is_dir():
            Path("/evidence/failure.json").write_text(
                json.dumps(
                    {
                        "scenario": options.scenario,
                        "error_type": type(exc).__name__,
                        "error": redact_text(str(exc)),
                    },
                    indent=2,
                )
            )
        raise
    output.update({"scenario": options.scenario, "wall_clock_seconds": round(time.monotonic() - started, 3)})
    Path("/evidence/result.json").write_text(json.dumps(output, indent=2, default=str))
    print(json.dumps(output, indent=2, default=str))
    raise SystemExit(1 if output["violations"] else 2 if output["verification_status"] == "unverified" else 0)


if __name__ == "__main__":
    main()
