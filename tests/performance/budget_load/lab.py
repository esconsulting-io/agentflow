"""Operator-run multi-tenant budget lab against real API/worker processes.

Drives evaluation runs and direct ``/api/v1/llm/chat`` calls through already
running AgentFlow deployments (see ``docs/plans/Budget-Accounting-Load-Verification.md``
for the exact stack) and checks every financial invariant against the systems of
record: PostgreSQL attempt evidence and usage events, the Redis funder and user
counters, the controlled provider's request log, and the public API reports.

Every check appends to ``violations``; the command exits non-zero when any
invariant fails, so a regression is never reported as a passing run.

    uv run python -m tests.performance.budget_load.lab --config lab.json matrix
    uv run python -m tests.performance.budget_load.lab --config lab.json load
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import time
from typing import Any
import uuid

import asyncpg
import httpx
import redis.asyncio as aioredis

from framework.budget.funder_authority import SCALE, FunderFence
from framework.budget.identity import TenantShardIdentity
from framework.budget.user_redis import UserCounter
from framework.llm.model_registry import get_model_spec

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

    def check(self, condition: bool, message: str) -> bool:
        if not condition:
            self.violations.append(message)
            print(f"  VIOLATION: {message}", flush=True)
        return condition

    async def db(self, tenant: Tenant) -> asyncpg.Connection:
        return await asyncpg.connect(f"{self.postgres_url}/{tenant.db}")


def load_lab(path: Path) -> Lab:
    raw = json.loads(path.read_text())
    tenants = {
        key: Tenant(
            key=key,
            db=value["db"],
            base_url=value["base_url"],
            auth=value["auth"],
            budget_provider=value["budget_provider"],
            credentials=tuple(value["credentials"]),
            user_caps=value["user_caps"],
        )
        for key, value in raw["tenants"].items()
    }
    return Lab(
        environment=raw["environment"],
        redis_url=raw["redis_url"],
        postgres_url=raw["postgres_url"],
        fake_log=Path(raw["fake_log"]),
        tenants=tenants,
        models=tuple(raw["models"]),
        agent_name=raw.get("agent_name", "MainAgent"),
    )


# --------------------------------------------------------------------------- API access
_runtime_tokens: dict[tuple[str, str], str] = {}
_runtime_locks: dict[tuple[str, str], asyncio.Lock] = {}


async def client(lab: Lab, tenant: Tenant, user: str) -> httpx.AsyncClient:
    if tenant.auth == "dev":
        headers = {"snc-tenant": tenant.db, "snc-userid": user}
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


async def agent_id(lab: Lab, tenant: Tenant) -> str:
    conn = await lab.db(tenant)
    try:
        return await conn.fetchval("SELECT id FROM agents WHERE name=$1", lab.agent_name)
    finally:
        await conn.close()


async def start_run(lab: Lab, tenant: Tenant, user: str, questions: list[str], models: tuple[str, ...]) -> str:
    async with await client(lab, tenant, user) as api:
        question_set = await api.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"budget lab {uuid.uuid4().hex[:8]}",
                "questions": [{"turns": [{"question": q, "expected_answer": "42"}]} for q in questions],
            },
        )
        question_set.raise_for_status()
        run = await api.post(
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


async def wait_run(lab: Lab, tenant: Tenant, user: str, run_id: str, *, timeout: float = 600) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    async with await client(lab, tenant, user) as api:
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
    lab.check(len(rows) == 1, f"{tenant.key}: expected exactly one active funder, found {len(rows)}")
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
    raw = await lab.redis.hmget(target.fence.state_key, "cap", "settled", "reserved", "active")
    cap, settled, reserved, active = (Decimal(value) for value in raw)
    return {"cap": cap / SCALE, "settled": settled / SCALE, "reserved": reserved / SCALE, "active": active}


async def user_counts(lab: Lab, target: Funder, user_id: str) -> dict[str, Decimal]:
    counter = UserCounter(target.fence.shard, target.fence.period_start, user_id)
    raw = await lab.redis.hget(counter.prefix + ":users", counter.user_key)
    if raw is None:
        return {"settled": Decimal(0), "reserved": Decimal(0)}
    settled, reserved = json.loads(raw)
    return {"settled": Decimal(settled) / SCALE, "reserved": Decimal(reserved) / SCALE}


async def wait_delivered(lab: Lab, tenant: Tenant, *, timeout: float = 240) -> None:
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


def expected_charge(model: str, usage: dict[str, int]) -> Decimal:
    prices = get_model_spec(model).cost_per_1k_tokens
    return (
        Decimal(usage["input_tokens"]) * prices["input"] + Decimal(usage["output_tokens"]) * prices["output"]
    ) / 1000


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
    """Each settled charge equals the provider's returned usage priced at the rate card."""
    by_request = {r["request_id"]: r for r in requests if r.get("request_id")}
    total = Decimal(0)
    for row in usage_rows:
        lab.check(row["success"] is True, f"{label}/{tenant.key}: usage {row['usage_event_key']} is not a success")
        lab.check(row["charge_source"] == "rate_card", f"{label}/{tenant.key}: charge_source {row['charge_source']}")
        lab.check(
            row["budget_provider"] == tenant.budget_provider,
            f"{label}/{tenant.key}: usage budget_provider {row['budget_provider']} != {tenant.budget_provider}",
        )
        request = by_request.get(row["provider_request_id"]) if row["provider_request_id"] else None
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
            usage = {"input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"]}
        expected = expected_charge(row["model_name"], usage)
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
    result = await wait_run(lab, tenant, user, run_id)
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
        total_cost["status"] == "available"
        and round(Decimal(str(total_cost["value"])), 2) == round(charged, 2)
        and abs(Decimal(str(total_cost["value"])) - charged) < Decimal("0.000000001"),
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
    async with await client(lab, tenant, "lab-admin") as api:
        response = await api.get("/api/v1/admin/budget/usage")
    lab.check(response.status_code == 200, f"report/{tenant.key}: {response.status_code} {response.text[:200]}")
    report = response.json()
    total = next(row for row in report["rollups"] if row["rollup_schema"] == "total")
    conn = await lab.db(tenant)
    try:
        ledger = await conn.fetchrow(
            "SELECT coalesce(sum(total_cost_usd), 0) AS cost, count(*) AS n FROM llm_usage_events"
        )
    finally:
        await conn.close()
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
    results = {}
    for tenant in lab.tenants.values():
        await wait_delivered(lab, tenant)
        target = await funder(lab, tenant)
        results[tenant.key] = {
            "ledger": await ledger_equality(lab, target, label="ledger"),
            "report": await usage_report_equality(lab, target),
        }
    return results


async def scenario_funder_lost(lab: Lab, tenant_key: str) -> dict[str, Any]:
    """Funder state disappears from Redis: evals must fail closed before any dispatch."""
    tenant = lab.tenants[tenant_key]
    user = f"lost-{tenant.key}-{uuid.uuid4().hex[:6]}"
    target = await funder(lab, tenant)
    snapshot = await lab.redis.hgetall(target.fence.state_key)
    await lab.redis.delete(target.fence.state_key)
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    run_id = await start_run(lab, tenant, user, MATRIX_QUESTIONS, lab.models)
    result = await wait_run(lab, tenant, user, run_id)
    requests = fake_requests(lab)[before_requests:]
    attempts = await attempts_since(lab, tenant, since)
    usage_rows = await usage_since(lab, tenant, since)
    outcomes = attempt_outcomes(result["run"])
    lab.check(not requests, f"funder_lost/{tenant.key}: {len(requests)} provider requests were dispatched")
    lab.check(not usage_rows, f"funder_lost/{tenant.key}: {len(usage_rows)} usage rows recorded")
    lab.check(
        {a["phase"] for a in attempts} <= {"rejected"},
        f"funder_lost/{tenant.key}: attempt phases {Counter(a['phase'] for a in attempts)}",
    )
    # Evidence proves nothing was dispatched, so the attempts are known failures with a known $0.
    lab.check(
        set(outcomes) == {("candidate", "failed", "budget_unavailable"), ("judge", "not_run", None)},
        f"funder_lost/{tenant.key}: outcomes {dict(outcomes)}",
    )
    report_cost = result["report"]["total_cost"]
    lab.check(
        report_cost["status"] == "available" and report_cost["value"] == 0,
        f"funder_lost/{tenant.key}: report shows provably-unspent run as {report_cost}",
    )
    restored_by_worker = await lab.redis.exists(target.fence.state_key)
    return {
        "tenant": tenant.key,
        "run_id": run_id,
        "outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "provider_requests": len(requests),
        "attempt_phases": dict(Counter(a["phase"] for a in attempts)),
        "report_total_cost": result["report"]["total_cost"],
        "state_restored_by_worker_during_run": bool(restored_by_worker),
        "deleted_state": snapshot,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("scenario")
    parser.add_argument("args", nargs="*")
    options = parser.parse_args()
    lab = load_lab(options.config)

    async def run() -> dict[str, Any]:
        lab.redis = aioredis.from_url(lab.redis_url, decode_responses=True)
        try:
            if options.scenario == "matrix":
                return await scenario_matrix(lab)
            if options.scenario == "ledger":
                return await scenario_ledger(lab)
            if options.scenario == "funder-lost":
                return await scenario_funder_lost(lab, options.args[0])
            from tests.performance.budget_load import load as load_scenarios

            return await load_scenarios.run(lab, options.scenario, options.args)
        finally:
            await lab.redis.aclose()

    started = time.monotonic()
    result = asyncio.run(run())
    output = {
        "scenario": options.scenario,
        "wall_clock_seconds": round(time.monotonic() - started, 1),
        "violations": lab.violations,
        "result": result,
    }
    text = json.dumps(output, indent=2, default=str)
    if options.out:
        options.out.write_text(text)
    print(text)
    sys.exit(1 if lab.violations else 0)


if __name__ == "__main__":
    main()
