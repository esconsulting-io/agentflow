"""PostgreSQL and Redis coverage for rerunning every failed slot and re-judging a run in one request."""

from __future__ import annotations

import asyncio
from collections import Counter
from decimal import Decimal
import json
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, text

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import evals as evals_endpoint
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.batch.job_store import get_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_current_tenant, get_database, tenant_context
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils import redis_pool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_evaluation_run_persistence import _CONFIGURED_REDIS_URL, _eventually, _SlowProviderLLM

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]

_CANDIDATE = {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}
# EvaluationJudgeAgent's configured judge, which a run without a requested judge uses.
_RUN_JUDGE = {
    "model_id": "openai/gpt-5.4-mini",
    "reasoning": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
}
_OVERRIDE_JUDGE = {"model_id": "openai/gpt-5.4", "reasoning": {"mode": "effort", "effort": "high"}}


class _ScriptedProvider(_SlowProviderLLM):
    """The provider boundary behind real dispatch admission, each call settling an exact 0.25 USD receipt.

    A candidate in ``fail_once`` raises once before anything is dispatched, so its attempt provably failed. A judge
    of a question in ``wrong`` returns a fail verdict. A candidate in ``hang`` waits until its chat is cancelled. A
    candidate in ``rendezvous`` answers only once every one of them is at the provider together.
    """

    def __init__(self, markers: tuple[str, ...]) -> None:
        super().__init__(markers)
        self.fail_once: set[str] = set()
        self.wrong: set[str] = set()
        self.hang: set[str] = set()
        self.rendezvous: asyncio.Barrier | None = None
        self.rendezvous_labels: set[str] = set()
        self.judge_calls: list[tuple[str, str, ReasoningConfig | None]] = []

    def _label(self, messages) -> tuple[str, bool]:
        label, _ = super()._label(messages)
        return label, label in self.hang

    def _get_intelligent_response(self, messages, tools):
        label, _ = self._label(messages)
        if label.startswith("judge:"):
            verdict = "fail" if label.removeprefix("judge:") in self.wrong else "pass"
            return json.dumps(
                {
                    "verdict": verdict,
                    "reason": "Compared with 42.",
                    "turns": [{"turn": 1, "verdict": verdict, "reason": "Compared with 42."}],
                }
            ), None
        return "42", None

    async def create_response(self, messages, model, temperature, stream=True, context=None, **kwargs):
        label, _ = self._label(messages)
        if label in self.fail_once:
            self.fail_once.remove(label)
            self.requests.append(label)
            raise RuntimeError("scripted provider outage before dispatch")
        if label.startswith("judge:"):
            self.judge_calls.append((label, model, kwargs.get("reasoning")))
        if label in self.rendezvous_labels and self.rendezvous is not None:
            await asyncio.wait_for(self.rendezvous.wait(), timeout=20)
        return await super().create_response(
            messages=messages, model=model, temperature=temperature, stream=stream, context=context, **kwargs
        )


class _Harness:
    def __init__(self, client: AsyncClient, tenant: str, agent_id: str) -> None:
        self.client = client
        self.tenant = tenant
        self.agent_id = agent_id
        self.question_set_ids: list[str] = []

    async def run(self, questions: list[str | list[str]], **extra) -> dict:
        """Start a run over ``questions``, each one turn or its ordered turns, every turn expecting 42."""
        question_set = await self.client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Bulk {uuid4().hex}",
                "questions": [
                    {
                        "turns": [
                            {"question": turn, "expected_answer": "42"}
                            for turn in ([question] if isinstance(question, str) else question)
                        ]
                    }
                    for question in questions
                ],
            },
        )
        assert question_set.status_code == 201, question_set.text
        self.question_set_ids.append(question_set.json()["id"])
        created = await self.client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": self.agent_id,
                "candidates": [_CANDIDATE],
                **extra,
            },
        )
        assert created.status_code == 202, created.text
        return created.json()

    async def active_job(self, run_id: str) -> dict:
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        return job

    async def process(self, run_id: str) -> dict:
        job = await self.active_job(run_id)
        metadata = parse_metadata_dict(job["metadata"])
        assert metadata is not None
        async with tenant_context(self.tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=job["id"],
                request_payload=_request_payload_from_job(job, metadata),
                budget_context=metadata["budget_context"],
                tenant_id=self.tenant,
                user_id=job["created_by_user_id"],
            )
        return await self.get(run_id)

    async def get(self, run_id: str) -> dict:
        response = await self.client.get(f"/api/v1/evals/runs/{run_id}")
        assert response.status_code == 200, response.text
        return response.json()


async def evaluation_harness(funded_processing_tenant, monkeypatch, provider: _SlowProviderLLM):
    """The evaluation API of the funded processing tenant with ``provider`` behind its MainAgent, torn down after."""
    from agentflow_core.config import settings as config

    context, _fence, _authority = funded_processing_tenant
    tenant = get_current_tenant()
    # Chat cancellation crosses requests through Redis, as deployed.
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for evaluation integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config.settings, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    register_runtime_catalog_modules()
    registry = DatabaseBackedRegistry(cache_enabled=False)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", registry)
    await registry.ensure_tenant_ready()
    database = await get_database()
    judge = await AgentDefinitionStore(database).get_agent_by_name("EvaluationJudgeAgent")
    assert judge is not None
    original_judge_config = dict(judge.llm_config)
    await AgentCatalogStore(database).update_agent(
        judge.id,
        {"llm_config": {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "low"}}},
    )
    agent = await AgentDefinitionStore(database).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    ServiceRegistry.register("llm_service", provider)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-bulk-{uuid4().hex}"), tenant_name=tenant, runtime_budget_context=context
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield _Harness(client, tenant, agent.id), database
    finally:
        # The processing tenant is shared by the session; its question-set list and runs are tenant-wide.
        async with database.async_session_factory() as session, session.begin():
            owner = {"owner": principal.user_id}
            await session.execute(text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_question_sets WHERE owner_user_id = :owner"), owner)
        await AgentCatalogStore(database).update_agent(judge.id, {"llm_config": original_judge_config})


@pytest.fixture
async def bulk_actions_harness(funded_processing_tenant, monkeypatch):
    provider = _ScriptedProvider(("Q1", "Q2", "Q3", "Q4"))
    async for bulk, database in evaluation_harness(funded_processing_tenant, monkeypatch, provider):
        yield bulk, provider, database


def _slots(run: dict) -> list[list[tuple]]:
    """Every attempt of every question slot: status, attempt number and its judges' model, reasoning and verdict."""
    return [
        [
            (
                attempt["attempt_number"],
                attempt["status"],
                [
                    (
                        judge["attempt_number"],
                        judge["model_id"],
                        judge["reasoning"]["effort"],
                        judge["status"],
                        judge["verdict"]["verdict"] if judge["verdict"] else None,
                    )
                    for judge in attempt["judge_attempts"]
                ],
            )
            for attempt in question["candidate_attempts"]
        ]
        for question in run["questions"]
    ]


async def test_recover_missing_answers_then_missing_scores_without_replacing_verdicts(bulk_actions_harness):
    bulk, provider, _ = bulk_actions_harness
    provider.fail_once = {"candidate:Q1", "judge:Q2"}
    provider.wrong = {"Q3"}
    run_id = (await bulk.run(["Q1: six times seven?", "Q2: six times seven?", "Q3: six times seven?"]))["id"]
    original = _slots(await bulk.process(run_id))
    for action, body in [
        ("rerun-failed", {"errors_only": True, "include_unknown": False}),
        ("rejudge", {"errors_only": True}),
    ]:
        url = f"/api/v1/evals/runs/{run_id}/{action}"
        assert (await bulk.client.post(f"{url}/preflight", json=body)).json()["count"] == 1
        response = await bulk.client.post(url, headers={"Idempotency-Key": uuid4().hex}, json=body)
        assert response.status_code == 202, response.text
        recovered = _slots(await bulk.process(run_id))
        assert recovered[2] == original[2]
    assert len(recovered[0]) == 2
    assert len(recovered[1]) == 1
    assert [judge[-1] for judge in recovered[1][0][2]] == [None, "pass"]
    assert recovered[0][-1][2][-1][-1] == "pass"


async def test_rerun_failed_and_rejudge_each_queue_one_job_that_runs_concurrently_and_records_its_judge(
    bulk_actions_harness, monkeypatch
) -> None:
    """Fails when rerun-failed misses or adds a slot (a passing or earlier attempt; a wrong-verdict or unknown one it
    was asked to include), queues more than one job or runs its items one at a time, lets a second bulk request or a
    single rerun into the run while it runs, or duplicates work on an Idempotency-Key replay; when a re-judge does not
    dispatch its override judge, does not record the judge each verdict came from, re-judges attempts outside its
    verdict filter, or numbers a new judge so it is not the newest; when the run detail hides bulk progress; or when
    the queries a bulk request makes grow with the attempts it queues."""
    bulk, provider, database = bulk_actions_harness
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    provider.fail_once = {"candidate:Q2", "candidate:Q4"}
    provider.wrong = {"Q3"}
    created = await bulk.run(["Q1: six times seven?", "Q2: six times seven?", "Q3: six times seven?", "Q4: 6 x 7?"])
    run_id = created["id"]
    first = await bulk.process(run_id)
    q4_attempt = first["questions"][3]["candidate_attempts"][0]
    # Q4's outcome became unknown: the worker lost track of a call that may have reached its provider.
    async with database.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE evaluation_candidate_attempts SET status = 'unknown' WHERE id = :id"), {"id": q4_attempt["id"]}
        )
    low = "low"
    assert _slots(await bulk.get(run_id)) == [
        [(1, "completed", [(1, _RUN_JUDGE["model_id"], low, "completed", "pass")])],
        [(1, "failed", [(1, _RUN_JUDGE["model_id"], low, "not_run", None)])],
        [(1, "completed", [(1, _RUN_JUDGE["model_id"], low, "completed", "fail")])],
        [(1, "unknown", [(1, _RUN_JUDGE["model_id"], low, "not_run", None)])],
    ]

    preflights = [
        (await bulk.client.post(f"/api/v1/evals/runs/{run_id}/rerun-failed/preflight", json=body)).json()
        for body in ({}, {"include_unknown": False})
    ]
    assert [(preflight["count"], preflight["budget_status"]) for preflight in preflights] == [
        (3, "available"),
        (2, "available"),
    ]
    key = uuid4().hex
    rerun = await bulk.client.post(
        f"/api/v1/evals/runs/{run_id}/rerun-failed", headers={"Idempotency-Key": key}, json={}
    )
    assert rerun.status_code == 202, rerun.text
    queued = await bulk.get(run_id)
    new_attempts = [question["candidate_attempts"][-1] for question in queued["questions"][1:]]
    assert rerun.json() == {
        "run_id": run_id,
        "kind": "rerun_failed",
        "count": 3,
        "attempt_ids": [attempt["id"] for attempt in new_attempts],
    }
    assert (queued["status"], queued["activity"]) == ("queued", {"kind": "rerun_failed", "enqueued": 3, "done": 0})
    job = await bulk.active_job(run_id)
    async with database.async_session_factory() as session:
        items = list(
            await session.scalars(
                text("SELECT item_data FROM batch_job_items WHERE job_id = :job_id ORDER BY item_index"),
                {"job_id": job["id"]},
            )
        )
    assert [json.loads(item) if isinstance(item, str) else item for item in items] == [
        {"candidate_attempt_id": attempt["id"]} for attempt in new_attempts
    ]

    # While the bulk job is queued, every other rerun of the run is refused and a replay queues nothing new.
    refused = [
        await bulk.client.post(
            f"/api/v1/evals/runs/{run_id}/rejudge", headers={"Idempotency-Key": uuid4().hex}, json={}
        ),
        await bulk.client.post(
            f"/api/v1/evals/runs/{run_id}/candidate-attempts/{q4_attempt['id']}/rerun",
            headers={"Idempotency-Key": uuid4().hex},
        ),
    ]
    assert [(response.status_code, response.json()["detail"]) for response in refused] == [
        (409, "An evaluation rerun cannot be queued while its run is active")
    ] * 2
    replay = await bulk.client.post(
        f"/api/v1/evals/runs/{run_id}/rerun-failed", headers={"Idempotency-Key": key}, json={}
    )
    assert (replay.status_code, replay.json()) == (202, rerun.json())
    assert await bulk.get(run_id) == queued

    # Both reruns must be at the provider together to answer: a job that ran them one at a time would stall here.
    provider.rendezvous = asyncio.Barrier(2)
    provider.rendezvous_labels = {"candidate:Q2", "candidate:Q4"}
    rerun_done = await bulk.process(run_id)
    judged_pass = (1, _RUN_JUDGE["model_id"], low, "completed", "pass")
    assert (rerun_done["status"], rerun_done["activity"]) == ("completed", None)
    assert [slot[1:] for slot in _slots(rerun_done)[1::2]] == [[(2, "completed", [judged_pass])]] * 2
    assert _slots(rerun_done)[2][-1] == (2, "completed", [(1, _RUN_JUDGE["model_id"], low, "completed", "fail")])

    queries: list[str] = []

    def count_query(connection, cursor, statement, parameters, context, executemany) -> None:  # noqa: ARG001
        queries.append(statement)

    async def rejudge(body: dict) -> tuple[dict, int]:
        preflight = await bulk.client.post(f"/api/v1/evals/runs/{run_id}/rejudge/preflight", json=body)
        assert preflight.status_code == 200, preflight.text
        queries.clear()
        event.listen(database.engine.sync_engine, "before_cursor_execute", count_query)
        try:
            response = await bulk.client.post(
                f"/api/v1/evals/runs/{run_id}/rejudge", headers={"Idempotency-Key": uuid4().hex}, json=body
            )
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count_query)
        assert response.status_code == 202, response.text
        assert (response.json()["count"], preflight.json()["count"]) == (len(response.json()["attempt_ids"]),) * 2
        query_count = len(queries)
        activity = (await bulk.get(run_id))["activity"]
        assert activity == {"kind": "rejudge", "enqueued": response.json()["count"], "done": 0}
        return response.json(), query_count

    # Only Q3 was judged wrong; its re-judge dispatches the override judge and records it beside the run's judge.
    only_fails, one_target_queries = await rejudge({"judge": _OVERRIDE_JUDGE, "only_verdict": "fail"})
    rejudged = await bulk.process(run_id)
    assert only_fails["count"] == 1
    assert _slots(rejudged)[2] == [
        (1, "completed", [(1, _RUN_JUDGE["model_id"], low, "completed", "fail")]),
        (
            2,
            "completed",
            [
                (1, _RUN_JUDGE["model_id"], low, "completed", "fail"),
                (2, _OVERRIDE_JUDGE["model_id"], "high", "completed", "fail"),
            ],
        ),
    ]
    assert provider.judge_calls[-1] == (
        "judge:Q3",
        _OVERRIDE_JUDGE["model_id"],
        ReasoningConfig(**_OVERRIDE_JUDGE["reasoning"]),
    )
    assert rejudged["judge"] == _RUN_JUDGE

    # Re-judging everything with the run's judge queues the four latest attempts in the same number of queries.
    calls_before = len(provider.judge_calls)
    everything, four_target_queries = await rejudge({})
    rejudged_all = await bulk.process(run_id)
    assert everything["count"] == 4
    assert four_target_queries == one_target_queries
    assert sorted(provider.judge_calls[calls_before:]) == [
        (f"judge:{marker}", _RUN_JUDGE["model_id"], ReasoningConfig(**_RUN_JUDGE["reasoning"]))
        for marker in ("Q1", "Q2", "Q3", "Q4")
    ]
    assert [slot[-1][2][-1] for slot in _slots(rejudged_all)] == [
        (2, _RUN_JUDGE["model_id"], low, "completed", "pass"),
        (2, _RUN_JUDGE["model_id"], low, "completed", "pass"),
        (3, _RUN_JUDGE["model_id"], low, "completed", "fail"),
        (2, _RUN_JUDGE["model_id"], low, "completed", "pass"),
    ]
    report = (await bulk.client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
    assert [(candidate["scored_attempts"], candidate["passed_attempts"]) for candidate in report["candidates"]] == [
        (4, 3)
    ]

    provider.wrong.clear()
    await rejudge({"only_verdict": "fail"})
    corrected = await bulk.process(run_id)
    assert _slots(corrected)[2][-1][2][-1][-1] == "pass"
    clean_preflight = await bulk.client.post(f"/api/v1/evals/runs/{run_id}/rerun-failed/preflight", json={})
    assert clean_preflight.status_code == 200
    assert clean_preflight.json()["count"] == 0


async def test_bulk_rerun_is_refused_when_its_projected_cost_exceeds_the_run_cap(bulk_actions_harness) -> None:
    """Fails when a rerun-failed that would outspend what its run cap has left is queued anyway, or its refusal does
    not say how many attempts would run, at what projected cost, and against which budget."""
    bulk, provider, _database = bulk_actions_harness
    provider.fail_once = {"candidate:Q2", "candidate:Q3"}
    created = await bulk.run(["Q1: six times seven?", "Q2: six times seven?", "Q3: six times seven?"], max_cost_usd="1")
    run_id = created["id"]
    finished = await bulk.process(run_id)
    # Q1's candidate and judge each settled 0.25 USD, so a rerun slot is projected at 0.50 and half the cap is left.
    preflight = await bulk.client.post(f"/api/v1/evals/runs/{run_id}/rerun-failed/preflight", json={})
    assert preflight.status_code == 200, preflight.text
    assert (
        preflight.json()["count"],
        Decimal(preflight.json()["projected_cost_usd"]),
        Decimal(preflight.json()["run_budget"]["limit"]["remaining_usd"]),
    ) == (2, Decimal("1.0"), Decimal("0.5"))

    refused = await bulk.client.post(
        f"/api/v1/evals/runs/{run_id}/rerun-failed", headers={"Idempotency-Key": uuid4().hex}, json={}
    )

    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["would_run"], Decimal(detail["projected_cost_usd"])) == (2, Decimal("1.0"))
    assert [
        (item["budget"], Decimal(item["cap_usd"]), Decimal(item["remaining_usd"])) for item in detail["budgets"]
    ] == [("run", Decimal("1"), Decimal("0.5"))]
    assert await bulk.get(run_id) == finished


async def test_cancelling_a_run_stops_its_bulk_job(bulk_actions_harness, monkeypatch) -> None:
    """Fails when cancelling a run whose bulk rerun is in flight does not stop the in-flight chat at its provider,
    still dispatches the items it has not started, or leaves the run processing the job."""
    bulk, provider, _database = bulk_actions_harness
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 1)
    provider.fail_once = {"candidate:Q1", "candidate:Q2"}
    created = await bulk.run(["Q1: six times seven?", "Q2: six times seven?"])
    run_id = created["id"]
    await bulk.process(run_id)
    provider.hang = {"candidate:Q1"}
    rerun = await bulk.client.post(
        f"/api/v1/evals/runs/{run_id}/rerun-failed", headers={"Idempotency-Key": uuid4().hex}, json={}
    )
    assert rerun.status_code == 202, rerun.text
    job_id = (await bulk.active_job(run_id))["id"]
    worker = asyncio.create_task(bulk.process(run_id))

    async def q1_rerun_in_flight() -> bool:
        attempt = (await bulk.get(run_id))["questions"][0]["candidate_attempts"][-1]
        return attempt["conversation_id"] is not None and provider.requests.count("candidate:Q1") == 2

    await _eventually(q1_rerun_in_flight)
    cancelled = await bulk.client.post(f"/api/v1/evals/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    await asyncio.wait_for(worker, timeout=30)

    run = await bulk.get(run_id)
    assert (run["status"], run["activity"]) == ("cancelled", None)
    assert [
        (attempt["status"], attempt["error_category"])
        for attempt in (q["candidate_attempts"][-1] for q in run["questions"])
    ] == [("unknown", "request_cancelled"), ("not_run", None)]
    assert provider.interrupted == ["candidate:Q1"]
    assert Counter(provider.requests) == Counter(["candidate:Q1", "candidate:Q2", "candidate:Q1"])
    assert (await get_status(job_id))["status"] == "cancelled"


async def test_slow_judge_does_not_hold_candidate_capacity_and_setup_reads_stay_constant(
    bulk_actions_harness, monkeypatch
):
    """A blocked scorer allows only candidate slots + judge slots + bounded handoff candidates to advance: three of
    the four questions. The run's settings are read once, however many attempts it has."""
    bulk, provider, database = bulk_actions_harness
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_JUDGE_CONCURRENCY_LIMIT", 1)
    fourth_candidate = asyncio.Event()
    judge_started = asyncio.Event()
    release_judge = asyncio.Event()
    candidate_calls = []
    original = provider.create_response

    async def blocked_judge(messages, **kwargs):
        label, _ = provider._label(messages)
        if label.startswith("judge:"):
            judge_started.set()
            await release_judge.wait()
        else:
            candidate_calls.append(label)
            if len(candidate_calls) == 4:
                fourth_candidate.set()
        return await original(messages=messages, **kwargs)

    monkeypatch.setattr(provider, "create_response", blocked_judge)
    counts = Counter()

    def count_setup(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("SELECT evaluation_runs.judge_request_overrides "):
            counts["judge_settings"] += 1
        if statement.startswith(
            "SELECT evaluation_runs.source_evaluation, evaluation_runs.agent_configuration, "
            "evaluation_runs.owner_user_id "
        ):
            counts["dispatch_settings"] += 1

    created = await bulk.run([f"Q{i + 1}: six times seven?" for i in range(4)])
    event.listen(database.engine.sync_engine, "before_cursor_execute", count_setup)
    work = asyncio.create_task(bulk.process(created["id"]))
    try:
        await asyncio.wait_for(judge_started.wait(), timeout=20)

        async def three_candidates_answered() -> bool:
            questions = (await bulk.get(created["id"]))["questions"]
            return [q["candidate_attempts"][-1]["status"] for q in questions].count("completed") == 3

        await _eventually(three_candidates_answered)
        # The candidate slot is free now, so only the bounded handoff keeps the fourth from its provider.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(fourth_candidate.wait(), timeout=2)
        pending = await bulk.get(created["id"])
        assert pending["status"] == "running"
        assert all(
            judge["verdict"] is None
            for question in pending["questions"]
            for attempt in question["candidate_attempts"]
            for judge in attempt["judge_attempts"]
        )
        release_judge.set()
        result = await asyncio.wait_for(work, timeout=30)
        assert result["status"] == "completed"
        assert all(
            attempt["judge_attempts"][-1]["verdict"]["verdict"] == "pass"
            for question in result["questions"]
            for attempt in question["candidate_attempts"]
        )
        assert counts == {"judge_settings": 1, "dispatch_settings": 1}
    finally:
        release_judge.set()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        event.remove(database.engine.sync_engine, "before_cursor_execute", count_setup)


async def test_multiturn_tool_violation_persists_a_deterministic_failure_without_judge_spend(bulk_actions_harness):
    bulk, provider, _database = bulk_actions_harness
    saved = await bulk.client.post(
        "/api/v1/evals/question-sets",
        json={
            "name": f"Requirements {uuid4().hex}",
            "questions": [
                {
                    "turns": [
                        {"question": "Q1: six times seven?", "expected_answer": "42"},
                        {
                            "question": "Q2: verify the answer",
                            "expected_answer": "42",
                            "required_tool_calls": ["retrieval"],
                        },
                    ]
                },
                {"turns": [{"question": "Q3: six times seven?", "expected_answer": "42"}]},
            ],
        },
    )
    assert saved.status_code == 201, saved.text
    created = await bulk.client.post(
        "/api/v1/evals/runs",
        headers={"Idempotency-Key": uuid4().hex},
        json={"question_set_ids": [saved.json()["id"]], "agent_id": bulk.agent_id, "candidates": [_CANDIDATE]},
    )
    assert created.status_code == 202, created.text
    completed = await bulk.process(created.json()["id"])
    question, model_question = completed["questions"]
    [attempt] = question["candidate_attempts"]
    [judge] = attempt["judge_attempts"]
    assert completed["status"] == attempt["status"] == judge["status"] == "completed"
    assert judge["conversation_id"] is None
    assert judge["verdict"] == {
        "verdict": "fail",
        "method": "tool_requirements",
        "reason": "Required tools were not called: retrieval.",
    }
    assert judge["turn_verdicts"] == [
        {
            "turn": 2,
            "verdict": "fail",
            "reason": "Required tools were not called: retrieval.",
        }
    ]
    assert [call[0] for call in provider.judge_calls] == ["judge:Q3"]
    assert judge["metrics"]["cost"]["value"] == 0
    assert judge["metrics"]["llm_calls"] == 0
    assert judge["judge_contract"]["serialization_version"] == "agentflow-judge-json-sections/v10"
    model_judge = model_question["candidate_attempts"][0]["judge_attempts"][0]
    for score in (judge, model_judge):
        reviewed = await bulk.client.put(
            f"/api/v1/evals/runs/{completed['id']}/judge-attempts/{score['id']}/review",
            json={"verdict": score["verdict"]["verdict"], "expected_revision": 0},
        )
        assert reviewed.status_code == 200, reviewed.text
    agreement = await bulk.client.get(f"/api/v1/evals/runs/{completed['id']}/judge-calibration")
    assert agreement.status_code == 200, agreement.text
    assert agreement.json()["label_count"] == 2
    assert {(group["method"], group["count"]) for group in agreement.json()["groups"]} == {
        ("model", 1),
        ("tool_requirements", 1),
    }
