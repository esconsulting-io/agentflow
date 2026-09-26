"""Concurrency, crash and rate-limit scenarios for the budget lab (see ``lab.py``)."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import os
import signal
import subprocess
import time
from typing import Any
import uuid

import httpx

from framework.identity.principal import local_dev_principal_ref
from tests.performance.budget_load.lab import (
    Funder,
    Lab,
    Tenant,
    attempt_outcomes,
    attempts_since,
    check_settlement_against_provider,
    client,
    fake_requests,
    funder,
    funder_counts,
    ledger_equality,
    run_conversations,
    start_run,
    usage_since,
    user_counts,
    wait_delivered,
    wait_run,
)

DIRECT_MODEL = "openai/gpt-5.4-mini"
DIRECT_MAX_TOKENS = 2000


class Watcher:
    """Samples every funder and user counter; any instant above its cap is a violation."""

    def __init__(self, lab: Lab, funders: dict[str, Funder], users: dict[str, tuple[Funder, str, Decimal]]):
        self.lab = lab
        self.funders = funders
        self.users = users
        self.peaks: dict[str, Decimal] = {}
        self.samples = 0
        self.over_cap: list[str] = []
        self._stop = asyncio.Event()

    async def run(self) -> None:
        while not self._stop.is_set():
            for key, target in self.funders.items():
                counts = await funder_counts(self.lab, target)
                exposure = counts["settled"] + counts["reserved"]
                self.peaks[f"funder:{key}"] = max(self.peaks.get(f"funder:{key}", Decimal(0)), exposure)
                if exposure > counts["cap"]:
                    self.over_cap.append(f"funder {key} exposure {exposure} > cap {counts['cap']}")
            for key, (target, user_id, cap) in self.users.items():
                counts = await user_counts(self.lab, target, user_id)
                exposure = counts["settled"] + counts["reserved"]
                self.peaks[f"user:{key}"] = max(self.peaks.get(f"user:{key}", Decimal(0)), exposure)
                if exposure > cap:
                    self.over_cap.append(f"user {key} exposure {exposure} > cap {cap}")
            self.samples += 1
            await asyncio.sleep(0.02)

    def stop(self) -> None:
        self._stop.set()


async def direct_call(
    lab: Lab, tenant: Tenant, user: str, text: str, *, stream: bool, model: str = DIRECT_MODEL
) -> dict[str, Any]:
    started = time.monotonic()
    async with await client(lab, tenant, user) as api:
        body = {
            "messages": [{"role": "user", "content": text}],
            "model": model,
            "max_tokens": DIRECT_MAX_TOKENS,
            "stream": stream,
            "temperature": 0,
        }
        try:
            if stream:
                async with api.stream("POST", "/api/v1/llm/chat", json=body, timeout=400) as response:
                    payload = (await response.aread()).decode()
                    status = response.status_code
            else:
                response = await api.post("/api/v1/llm/chat", json=body, timeout=400)
                payload, status = response.text, response.status_code
        except httpx.HTTPError as exc:
            payload, status = f"{type(exc).__name__}: {exc}", None
    return {"status": status, "body": payload[:400], "seconds": round(time.monotonic() - started, 2), "text": text}


async def set_user_cap(lab: Lab, tenant: Tenant, admin: str, user_id: str, cap: Decimal) -> None:
    async with await client(lab, tenant, admin) as api:
        response = await api.put(
            "/api/v1/admin/budget/users", json={"user_id": user_id, "user_cap_usd": float(cap), "reason": "budget lab"}
        )
        response.raise_for_status()


async def set_funder_cap(lab: Lab, tenant: Tenant, admin: str, cap: Decimal) -> dict[str, Any]:
    async with await client(lab, tenant, admin) as api:
        response = await api.put("/api/v1/admin/budget", json={"tenant_cap_usd": float(cap), "reason": "budget lab"})
        lab.check(
            response.status_code == 200, f"{tenant.key}: PUT /budget {response.status_code} {response.text[:300]}"
        )
        return response.json()


async def probe_ceiling(lab: Lab, tenant: Tenant, user: str) -> Decimal:
    """One real call tells the lab exactly what admission reserves for the direct request shape."""
    since = datetime.now(timezone.utc)
    result = await direct_call(lab, tenant, user, "probe the reservation", stream=False)
    lab.check(result["status"] == 200, f"probe/{tenant.key}: {result}")
    attempts = await attempts_since(lab, tenant, since)
    lab.check(len(attempts) == 1, f"probe/{tenant.key}: {len(attempts)} attempts")
    return attempts[0]["reserved_ceiling_usd"]


def classify(results: list[dict[str, Any]]) -> Counter:
    return Counter(
        "ok" if r["status"] == 200 and '"error' not in r["body"][:40] else f"{r['status']}:{r['body'][:120]}"
        for r in results
    )


async def scenario_load(lab: Lab, args: list[str]) -> dict[str, Any]:
    syncly, byo, qa = lab.tenants["syncly"], lab.tenants["byo"], lab.tenants["qa"]
    tag = uuid.uuid4().hex[:6]
    direct_user = f"direct-{tag}"
    hang_user = f"hang-{tag}"
    qa_user = f"qa-direct-{tag}"
    direct_calls = int(args[0]) if args else 40
    admit_budget = int(args[1]) if len(args) > 1 else 25
    qa_direct_calls = 15

    ceiling = await probe_ceiling(lab, syncly, f"probe-{tag}")
    direct_user_id = local_dev_principal_ref(subject=direct_user).user_id
    user_cap = ceiling * admit_budget + ceiling / 2
    await set_user_cap(lab, syncly, f"admin-{tag}", direct_user_id, user_cap)

    targets = {key: await funder(lab, lab.tenants[key]) for key in ("syncly", "byo", "qa")}
    await wait_delivered(lab, qa)
    qa_now = await funder_counts(lab, targets["qa"])
    qa_cap = qa_now["settled"] + qa_now["reserved"] + Decimal("0.30")
    qa_cap_response = await set_funder_cap(lab, qa, f"admin-{tag}", qa_cap)
    targets["qa"] = await funder(lab, qa)  # the cap change issues a new policy digest

    watcher = Watcher(lab, targets, {"direct": (targets["syncly"], direct_user_id, user_cap)})
    watch_task = asyncio.create_task(watcher.run())
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    started = time.monotonic()

    eval_questions = [
        f"[tool] What is 6 times 7? ({tag}-1)",
        f"[tool] Multiply six by seven. ({tag}-2)",
        f"What is the answer? ({tag}-3)",
        f"[slow] What is the answer, slowly? ({tag}-4)",
    ]
    runs = {
        "syncly": asyncio.create_task(start_run(lab, syncly, f"eval-{tag}", eval_questions, lab.models)),
        "byo": asyncio.create_task(
            start_run(lab, byo, f"eval-{tag}", [*eval_questions, f"[hang] Never answer ({tag}-5)"], lab.models)
        ),
        "qa": asyncio.create_task(start_run(lab, qa, f"eval-{tag}", eval_questions, lab.models)),
    }
    direct = [
        direct_call(lab, syncly, direct_user, f"[slow] direct {tag} #{i}", stream=bool(i % 2))
        for i in range(direct_calls)
    ]
    direct += [
        direct_call(lab, qa, qa_user, f"[slow] qa direct {tag} #{i}", stream=bool(i % 2))
        for i in range(qa_direct_calls)
    ]
    direct += [direct_call(lab, syncly, hang_user, f"[hang] direct {tag} #{i}", stream=False) for i in range(3)]
    direct_results = await asyncio.gather(*direct)
    run_ids = {key: await task for key, task in runs.items()}
    run_results = {}
    for key, run_id in run_ids.items():
        tenant = lab.tenants[key]
        run_results[key] = await wait_run(lab, tenant, f"eval-{tag}", run_id, timeout=900)
    wall_clock = time.monotonic() - started
    for tenant in (syncly, byo, qa):
        await wait_delivered(lab, tenant)
    watcher.stop()
    await watch_task

    requests = fake_requests(lab)[before_requests:]
    for violation in watcher.over_cap[:20]:
        lab.check(False, f"load: {violation}")

    # --- direct calls on the user-capped Syncly user
    syncly_attempts = await attempts_since(lab, syncly, since)
    direct_attempts = [a for a in syncly_attempts if a["user_id"] == direct_user_id]
    dispatched_ids = {r["request_id"] for r in requests if r.get("request_id")}
    denied = [a for a in direct_attempts if a["phase"] == "rejected"]
    admitted = [a for a in direct_attempts if a["phase"] != "rejected"]
    lab.check(denied, "load: the user cap denied no direct call")
    lab.check(
        not {a["request_id"] for a in denied} & dispatched_ids,
        "load: a denied direct call reached the provider",
    )
    lab.check(
        {a["request_id"] for a in admitted} <= dispatched_ids,
        "load: an admitted direct call never reached the provider",
    )
    direct_outcomes = classify([r for r in direct_results if f"direct {tag}" in r["text"] and "qa" not in r["text"]])
    user_final = await user_counts(lab, targets["syncly"], direct_user_id)

    # --- settlement equals provider usage x rate card, for every tenant
    usage_by_tenant = {}
    for tenant in (syncly, byo, qa):
        rows = await usage_since(lab, tenant, since)
        usage_by_tenant[tenant.key] = check_settlement_against_provider(lab, tenant, rows, requests, "load")
        tenant_attempts = await attempts_since(lab, tenant, since)
        dispatched = [a for a in tenant_attempts if a["phase"] != "rejected"]
        tenant_requests = [r for r in requests if r.get("credential") in tenant.credentials]
        lab.check(
            len(tenant_requests) == len(dispatched),
            f"load/{tenant.key}: provider saw {len(tenant_requests)} requests, {len(dispatched)} attempts dispatched",
        )

    # --- hanging calls keep their holds and are uncertain
    hang_attempts = [a for a in syncly_attempts if a["user_id"] == local_dev_principal_ref(subject=hang_user).user_id]
    lab.check(
        hang_attempts and {a["phase"] for a in hang_attempts} == {"unknown"},
        f"load: hanging direct calls {Counter(a['phase'] for a in hang_attempts)}",
    )
    ledgers = {key: await ledger_equality(lab, target, label="load") for key, target in targets.items()}
    return {
        "config": {
            "direct_calls_syncly": direct_calls,
            "direct_calls_qa": qa_direct_calls,
            "hanging_direct_calls": 3,
            "direct_model": DIRECT_MODEL,
            "direct_max_tokens": DIRECT_MAX_TOKENS,
            "direct_reservation_ceiling_usd": str(ceiling),
            "direct_user_cap_usd": str(user_cap),
            "qa_funder_cap_usd": str(qa_cap),
            "qa_cap_response_remaining": qa_cap_response.get("primary_budget", {}).get("remaining_usd"),
            "eval_questions": eval_questions,
            "eval_models": lab.models,
        },
        "wall_clock_seconds": round(wall_clock, 1),
        "provider_requests": len(requests),
        "provider_requests_by_credential": dict(Counter(r["credential"] for r in requests)),
        "provider_requests_by_mode": dict(Counter(r["mode"] for r in requests)),
        "watcher": {"samples": watcher.samples, "peaks": {k: str(v) for k, v in watcher.peaks.items()}},
        "direct_syncly": {
            "attempts": len(direct_attempts),
            "admitted": len(admitted),
            "denied": len(denied),
            "http_outcomes": dict(direct_outcomes),
            "user_counter": {k: str(v) for k, v in user_final.items()},
        },
        "direct_qa": dict(classify([r for r in direct_results if "qa direct" in r["text"]])),
        "hang": dict(Counter(a["phase"] for a in hang_attempts)),
        "runs": {
            key: {
                "run_id": run_ids[key],
                "status": result["run"]["status"],
                "outcomes": {"/".join(str(p) for p in k): v for k, v in attempt_outcomes(result["run"]).items()},
                "report_total_cost": result["report"]["total_cost"],
                "conversations": len(run_conversations(result["run"])),
            }
            for key, result in run_results.items()
        },
        "settled_by_tenant_usd": {k: str(v) for k, v in usage_by_tenant.items()},
        "ledgers": ledgers,
    }


async def scenario_kill(lab: Lab, args: list[str]) -> dict[str, Any]:
    """kill -9 the worker with provider calls in flight; recovery must not dispatch or settle twice."""
    tenant = lab.tenants[args[0]]
    restart_command = os.environ["LAB_WORKER_RESTART"]
    worker_port = os.environ["LAB_WORKER_PORT"]
    tag = uuid.uuid4().hex[:6]
    user = f"kill-{tag}"
    target = await funder(lab, tenant)
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    questions = [f"[slow] Kill window question {tag}-{i}" for i in range(3)]
    run_id = await start_run(lab, tenant, user, questions, lab.models)
    # Wait until the provider holds in-flight requests for this run, then kill -9 the worker.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        in_flight = [r for r in fake_requests(lab)[before_requests:] if tag in (r.get("text") or "")]
        if len(in_flight) >= 4:
            break
        await asyncio.sleep(0.2)
    pids = subprocess.run(["lsof", "-ti", f"tcp:{worker_port}", "-sTCP:LISTEN"], capture_output=True, text=True)
    killed = [int(pid) for pid in pids.stdout.split()]
    for pid in killed:
        os.kill(pid, signal.SIGKILL)
    requests_at_kill = [r for r in fake_requests(lab)[before_requests:] if tag in (r.get("text") or "")]
    killed_at = datetime.now(timezone.utc)
    await asyncio.sleep(2)
    subprocess.Popen(restart_command, shell=True, start_new_session=True)
    conn = await lab.db(tenant)
    try:
        # Time compression, not a product path: the 900 s claim lease would otherwise delay recovery.
        await asyncio.sleep(20)
        expired = await conn.execute(
            "UPDATE batch_jobs SET lease_expires_at = now() - interval '1 second' WHERE status='processing'"
        )
    finally:
        await conn.close()
    result = await wait_run(lab, tenant, user, run_id, timeout=900)
    await wait_delivered(lab, tenant)
    requests = [r for r in fake_requests(lab)[before_requests:] if tag in (r.get("text") or "")]
    attempts = await attempts_since(lab, tenant, since)
    interrupted = [a for a in attempts if a["phase"] in {"dispatchable", "unknown"}]
    per_question = Counter(next(q for q in questions if q in (r.get("text") or "")) for r in requests)
    lab.check(
        all(count == len(lab.models) for count in per_question.values()) and len(per_question) == len(questions),
        f"kill: candidate prompts dispatched per question {dict(per_question)} (re-dispatch if > {len(lab.models)})",
    )
    outcomes = attempt_outcomes(result["run"])
    lab.check(interrupted, "kill: no provider attempt was interrupted by the kill")
    ledger = await ledger_equality(lab, target, label="kill")
    return {
        "tenant": tenant.key,
        "run_id": run_id,
        "killed_pids": killed,
        "killed_at": killed_at.isoformat(),
        "requests_in_flight_at_kill": len(requests_at_kill),
        "run_requests_total": len(requests),
        "per_question_dispatches": dict(per_question),
        "lease_expired": expired,
        "run_status": result["run"]["status"],
        "outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "report_total_cost": result["report"]["total_cost"],
        "attempt_phases": dict(Counter(a["phase"] for a in attempts)),
        "ledger": ledger,
    }


async def scenario_rpm(lab: Lab, args: list[str]) -> dict[str, Any]:
    """The Redis RPM limiter configured on the qa deployment bounds that tenant only."""
    limited, other = lab.tenants[args[0]], lab.tenants[args[1]]
    limit = int(args[2])
    burst = 20
    tag = uuid.uuid4().hex[:6]
    while datetime.now(timezone.utc).second > 40:  # keep the burst inside one limiter window
        await asyncio.sleep(1)
    window = int(time.time() // 60)
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    calls = [direct_call(lab, limited, f"rpm-{tag}", f"rpm limited {tag} #{i}", stream=False) for i in range(burst)]
    calls += [direct_call(lab, other, f"rpm-{tag}", f"rpm other {tag} #{i}", stream=False) for i in range(burst)]
    eval_run = asyncio.create_task(
        start_run(lab, limited, f"rpm-eval-{tag}", [f"What is the answer? ({tag})"], lab.models)
    )
    results = await asyncio.gather(*calls)
    run_id = await eval_run
    run = await wait_run(lab, limited, f"rpm-eval-{tag}", run_id)
    requests = fake_requests(lab)[before_requests:]
    limited_results = classify([r for r in results if "rpm limited" in r["text"]])
    other_results = classify([r for r in results if "rpm other" in r["text"]])
    limited_requests = [r for r in requests if r.get("credential") in limited.credentials]
    other_requests = [r for r in requests if r.get("credential") in other.credentials]
    counter = await lab.redis.get(f"rate_limit:llm:tenant:{limited.db}:{window}")
    other_counter = await lab.redis.get(f"rate_limit:llm:tenant:{other.db}:{window}")
    limited_attempts = await attempts_since(lab, limited, since)
    lab.check(
        len(limited_requests) <= limit, f"rpm: {len(limited_requests)} provider requests for {limited.key} > {limit}"
    )
    lab.check(
        int(counter or 0) == len(limited_requests),
        f"rpm: limiter counter {counter} != provider requests {len(limited_requests)}",
    )
    lab.check(
        other_results == Counter({"ok": burst}), f"rpm: {other.key} affected by {limited.key} limit {other_results}"
    )
    lab.check(len(other_requests) == burst, f"rpm: {other.key} provider requests {len(other_requests)} != {burst}")
    lab.check(other_counter is None, f"rpm: {other.key} has a limiter counter {other_counter}")
    lab.check(
        len([a for a in limited_attempts if a["phase"] != "rejected"]) == len(limited_requests),
        f"rpm: {limited.key} dispatched attempts differ from provider requests",
    )
    outcomes = attempt_outcomes(run["run"])
    lab.check(
        all(status == "failed" for (_, status, category) in outcomes if category == "agent_rate_limit"),
        f"rpm: rate-limited eval attempts are not failed-without-charge {dict(outcomes)}",
    )
    return {
        "limit_per_minute": limit,
        "window": window,
        "limited_tenant": limited.key,
        "limited_http": dict(limited_results),
        "limited_provider_requests": len(limited_requests),
        "limited_counter": counter,
        "limited_attempt_phases": dict(Counter(a["phase"] for a in limited_attempts)),
        "other_tenant": other.key,
        "other_http": dict(other_results),
        "other_provider_requests": len(other_requests),
        "eval_outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "eval_report_total_cost": run["report"]["total_cost"],
    }


async def scenario_fresh_unestimated(lab: Lab, args: list[str]) -> dict[str, Any]:
    """#1580 class: first chats on a fresh tenant use a model admission cannot estimate."""
    fresh, other = lab.tenants[args[0]], lab.tenants[args[1]]
    model = args[2]
    tag = uuid.uuid4().hex[:6]

    async def authority_state() -> list[dict[str, Any]]:
        conn = await lab.db(fresh)
        try:
            rows = await conn.fetch("SELECT status, cap_usd, policy_template_id FROM funder_authorities")
        finally:
            await conn.close()
        return [dict(row) for row in rows]

    before_requests = len(fake_requests(lab))
    steps: list[dict[str, Any]] = [{"step": "before", "authority": await authority_state()}]
    first = await direct_call(lab, fresh, f"fresh-{tag}", f"fresh first {tag}", stream=False, model=model)
    steps.append({"step": "first unestimated chat", "http": first["status"], "body": first["body"][:200]})
    steps.append({"step": "after first", "authority": await authority_state()})
    deadline = time.monotonic() + 180
    while not any(row["status"] == "active" for row in await authority_state()) and time.monotonic() < deadline:
        await asyncio.sleep(3)
    steps.append({"step": "enrolled", "authority": await authority_state()})
    second = await direct_call(lab, fresh, f"fresh-{tag}", f"fresh second {tag}", stream=False, model=model)
    steps.append({"step": "unestimated chat after enrollment", "http": second["status"], "body": second["body"][:200]})
    steps.append({"step": "after second", "authority": await authority_state()})
    flowing = await asyncio.gather(
        direct_call(lab, fresh, f"fresh-{tag}", f"fresh estimated {tag}", stream=False),
        direct_call(lab, other, f"fresh-{tag}", f"other tenant {tag}", stream=False),
    )
    steps.append({"step": "estimated chats", "http": [r["status"] for r in flowing]})
    steps.append({"step": "final", "authority": await authority_state()})
    requests = fake_requests(lab)[before_requests:]
    unestimated_texts = {f"fresh first {tag}", f"fresh second {tag}"}
    unestimated_dispatches = [r for r in requests if r["api"] == "unrouted" or r.get("text") in unestimated_texts]
    lab.check(not unestimated_dispatches, f"fresh: unestimated chats reached the provider {unestimated_dispatches}")
    lab.check([r["status"] for r in flowing] == [200, 200], f"fresh: enforced dispatch stopped flowing {flowing}")
    lab.check(
        [row["status"] for row in await authority_state()] == ["active"],
        f"fresh: funder authority {await authority_state()}",
    )
    return {"model": model, "steps": steps, "provider_requests": len(requests)}


async def scenario_user_cap_eval(lab: Lab, args: list[str]) -> dict[str, Any]:
    """An evaluation denied by its user's cap reports the user cap, and dispatches nothing."""
    tenant = lab.tenants[args[0]]
    tag = uuid.uuid4().hex[:6]
    user = f"capped-{tag}"
    await set_user_cap(lab, tenant, f"admin-{tag}", local_dev_principal_ref(subject=user).user_id, Decimal("0.01"))
    before_requests = len(fake_requests(lab))
    since = datetime.now(timezone.utc)
    run_id = await start_run(lab, tenant, user, [f"What is the answer? ({tag})"], lab.models)
    result = await wait_run(lab, tenant, user, run_id)
    requests = [r for r in fake_requests(lab)[before_requests:] if tag in (r.get("text") or "")]
    attempts = await attempts_since(lab, tenant, since)
    outcomes = attempt_outcomes(result["run"])
    lab.check(not requests, f"user-cap: {len(requests)} requests dispatched")
    lab.check(
        set(outcomes) == {("candidate", "failed", "user_budget"), ("judge", "not_run", None)},
        f"user-cap: outcomes {dict(outcomes)}",
    )
    return {
        "run_id": run_id,
        "outcomes": {"/".join(str(p) for p in k): v for k, v in outcomes.items()},
        "attempt_phases": dict(Counter(a["phase"] for a in attempts)),
        "errors": [
            attempt["error"] for question in result["run"]["questions"] for attempt in question["candidate_attempts"]
        ],
        "report_total_cost": result["report"]["total_cost"],
    }


async def run(lab: Lab, scenario: str, args: list[str]) -> dict[str, Any]:
    if scenario == "load":
        return await scenario_load(lab, args)
    if scenario == "kill":
        return await scenario_kill(lab, args)
    if scenario == "rpm":
        return await scenario_rpm(lab, args)
    if scenario == "user-cap-eval":
        return await scenario_user_cap_eval(lab, args)
    if scenario == "fresh-unestimated":
        return await scenario_fresh_unestimated(lab, args)
    raise SystemExit(f"unknown scenario {scenario}")
