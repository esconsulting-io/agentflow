"""PostgreSQL and Redis coverage for several evaluation runs sharing one tenant in one process."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.app.agent_chat_execution import execute_agent_chat
from agentflow_core.app.endpoints import (
    agents as agents_endpoint,
    conversations as conversations_endpoint,
    evals as evals_endpoint,
)
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.config import settings as config
from agentflow_core.database import admission_retry, connection
from agentflow_core.database.admission_retry import retrying_database_admission
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.tenant_registry import background_admission_limit
from agentflow_core.evals.improvement import run_progress
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.integration.test_evaluation_bulk_actions import _Harness, evaluation_harness
from tests.integration.test_evaluation_run_persistence import _eventually, _SlowProviderLLM

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]

_RUNS = ("A", "B", "C")
_QUESTIONS_PER_RUN = 4
_CANDIDATE_LIMIT = 4
_JUDGE_LIMIT = 2
_PAGE_LOAD_QUESTIONS = 9


class _GatedProvider(_SlowProviderLLM):
    """The provider boundary behind real dispatch admission; every call waits until ``answering`` is set.

    ``active`` and ``peak`` count the calls at the provider per role, and ``requests`` lists calls in arrival order.
    """

    def __init__(self) -> None:
        super().__init__(
            (
                *(f"{run}{number}" for run in _RUNS for number in range(_QUESTIONS_PER_RUN)),
                *(f"S{number:02d}" for number in range(_PAGE_LOAD_QUESTIONS)),
                "CHAT",
            )
        )
        self.answering = asyncio.Event()
        self.active = {"candidate": 0, "judge": 0, "chat": 0}
        self.peak = {"candidate": 0, "judge": 0, "chat": 0}

    def _get_intelligent_response(self, messages, tools):
        if self._label(messages)[0] != "candidate:CHAT":
            return super()._get_intelligent_response(messages, tools)
        if self.requests.count("candidate:CHAT") > 1:
            return "Attachments checked.", None
        call = SimpleNamespace(
            id=f"call_{uuid4().hex}", function=SimpleNamespace(name="search_attachments", arguments="{}")
        )
        return None, [call]

    async def create_response(self, messages, model, temperature, stream=True, context=None, **kwargs):
        label = self._label(messages)[0]
        # A live chat turn is not an evaluation candidate, so it never counts towards the candidate limit.
        role = "chat" if label == "candidate:CHAT" else label.split(":")[0]
        self.active[role] += 1
        self.peak[role] = max(self.peak[role], self.active[role])
        try:
            await self.answering.wait()
            await asyncio.sleep(0.25)
            return await super().create_response(
                messages=messages, model=model, temperature=temperature, stream=stream, context=context, **kwargs
            )
        finally:
            self.active[role] -= 1


@pytest.fixture
async def concurrent_runs_harness(funded_processing_tenant, monkeypatch):
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", _CANDIDATE_LIMIT)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_JUDGE_CONCURRENCY_LIMIT", _JUDGE_LIMIT)
    provider = _GatedProvider()
    async for harness, _database in evaluation_harness(funded_processing_tenant, monkeypatch, provider):
        yield harness, provider


async def _process(harness: _Harness, run_id: str) -> dict:
    """Process a run as the batch worker does: inside the evaluation job's retrying admission scope."""
    async with retrying_database_admission("evaluation_run"):
        return await harness.process(run_id)


async def _hold_sessions(harness: _Harness, count: int, release: asyncio.Event, *, background: bool) -> list:
    """Start ``count`` tasks that each hold one tenant session until ``release``; return them once all hold one."""
    registry = connection._active_tenant_database_registry()
    entry = registry._entries[harness.tenant]
    holding = []

    async def hold() -> None:
        async with contextlib.AsyncExitStack() as stack:
            if background:
                await stack.enter_async_context(retrying_database_admission("evaluation_run"))
            await stack.enter_async_context(registry.session(entry))
            holding.append(1)
            await release.wait()

    holders = [asyncio.create_task(hold()) for _ in range(count)]
    await _eventually(lambda: len(holding) == count)
    return holders


@contextlib.contextmanager
def _quick_refusals(monkeypatch):
    """Refuse a saturated admission after 0.1 s instead of the production wait, which these tests do not measure."""
    registry = connection._active_tenant_database_registry()
    with monkeypatch.context() as patch:
        patch.setattr(registry, "settings", registry.settings.model_copy(update={"admission_timeout_seconds": 0.1}))
        yield


def _observe_refusals(monkeypatch) -> SimpleNamespace:
    """Count the pauses the admission retry takes after a refusal; ``skipped_seconds`` moves its deadline clock."""
    loop = asyncio.get_running_loop()
    seen = SimpleNamespace(refusals=0, skipped_seconds=0)

    async def pause(seconds: float) -> None:
        seen.refusals += 1
        await asyncio.sleep(seconds)

    clock = SimpleNamespace(time=lambda: loop.time() + seen.skipped_seconds)
    monkeypatch.setattr(admission_retry, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, sleep=pause))
    return seen


async def _start_run(harness: _Harness, run: str) -> str:
    created = await harness.run([f"{run}{number}: six times seven?" for number in range(_QUESTIONS_PER_RUN)])
    return created["id"]


async def test_concurrent_runs_share_one_limit_in_turns_while_reads_and_worker_polls_succeed(
    concurrent_runs_harness,
) -> None:
    """Fails when N runs in one tenant dispatch N times the candidate or judge limit, when a later run waits for an
    earlier one to finish, when an execution waiting for its turn or its model holds a database session, when an API
    read or a worker poll fails during the load, or when any run, answer or verdict does not complete."""
    harness, provider = concurrent_runs_harness
    run_ids = [await _start_run(harness, run) for run in _RUNS]
    first = asyncio.create_task(_process(harness, run_ids[0]))
    await _eventually(lambda: provider.active["candidate"] == _CANDIDATE_LIMIT)
    others = [asyncio.create_task(_process(harness, run_id)) for run_id in run_ids[1:]]

    entry = connection._active_tenant_database_registry()._entries[harness.tenant]

    async def runs_claimed() -> bool:
        jobs = [await harness.active_job(run_id) for run_id in run_ids]
        return all(job["status"] == "processing" for job in jobs)

    await _eventually(runs_claimed)
    await _eventually(lambda: entry.active_leases == entry.pending_leases == 0)
    assert provider.active == {"candidate": _CANDIDATE_LIMIT, "judge": 0, "chat": 0}

    loaded = asyncio.gather(first, *others)
    provider.answering.set()
    worker = BatchJobWorker(harness.tenant)
    reads = 0
    while not loaded.done():
        listed = await harness.client.get("/api/v1/evals/runs")
        assert listed.status_code == 200, listed.text
        await worker.poll()
        reads += 1
        await asyncio.sleep(0.05)
    runs = await loaded

    assert reads > 1
    assert provider.peak == {"candidate": _CANDIDATE_LIMIT, "judge": _JUDGE_LIMIT, "chat": 0}
    candidates = [label.removeprefix("candidate:")[0] for label in provider.requests if label.startswith("candidate:")]
    # Run A holds the whole limit when B and C arrive; each then gets turns before either has had all of its own.
    assert set(candidates[_CANDIDATE_LIMIT : _CANDIDATE_LIMIT + 4]) == {"B", "C"}
    assert len(provider.requests) == len(set(provider.requests)) == 2 * len(_RUNS) * _QUESTIONS_PER_RUN
    assert [run["status"] for run in runs] == ["completed"] * len(_RUNS)
    attempts = [attempt for run in runs for question in run["questions"] for attempt in question["candidate_attempts"]]
    assert [attempt["status"] for attempt in attempts] == ["completed"] * (len(_RUNS) * _QUESTIONS_PER_RUN)
    assert [judge["verdict"]["verdict"] for attempt in attempts for judge in attempt["judge_attempts"]] == [
        "pass"
    ] * len(attempts)


async def test_cancelling_a_run_that_waits_for_a_turn_ends_it_without_dispatch(concurrent_runs_harness) -> None:
    """Fails when a cancelled run's waiting executions still reach the provider, when the cancelled run stays open, or
    when its turns are lost to the run that keeps going."""
    harness, provider = concurrent_runs_harness
    running, waiting = [await _start_run(harness, run) for run in ("A", "B")]
    first = asyncio.create_task(_process(harness, running))
    await _eventually(lambda: provider.active["candidate"] == _CANDIDATE_LIMIT)
    second = asyncio.create_task(_process(harness, waiting))

    async def claimed() -> bool:
        return (await harness.active_job(waiting))["status"] == "processing"

    await _eventually(claimed)
    cancelled = await harness.client.post(
        f"/api/v1/evals/runs/{waiting}/cancel", headers={"Idempotency-Key": uuid4().hex}
    )
    assert cancelled.status_code == 200, cancelled.text

    provider.answering.set()
    assert [run["status"] for run in await asyncio.gather(first, second)] == ["completed", "cancelled"]
    assert {label.split(":")[1][0] for label in provider.requests} == {"A"}
    assert len(provider.requests) == 2 * _QUESTIONS_PER_RUN


async def test_background_sessions_leave_interactive_admission_free(concurrent_runs_harness, monkeypatch) -> None:
    """Fails when work retrying admission can hold every tenant admission slot, so that an interactive read waits
    for it or is refused, or when the background session past the cap is refused instead of waiting for a slot."""
    harness, _provider = concurrent_runs_harness
    run_id = await _start_run(harness, "A")
    registry = connection._active_tenant_database_registry()
    cap = background_admission_limit(registry.settings.tenant_admission_limit)
    assert cap < registry.settings.tenant_admission_limit
    release = asyncio.Event()
    admission = _observe_refusals(monkeypatch)
    holders = await _hold_sessions(harness, cap, release, background=True)
    try:
        with _quick_refusals(monkeypatch):
            async with tenant_context(harness.tenant):
                blocked = asyncio.create_task(run_progress(run_id))
            listed = await harness.client.get("/api/v1/evals/runs")
            assert listed.status_code == 200, listed.text
            await _eventually(lambda: admission.refusals >= 2)
        assert not blocked.done()
    finally:
        release.set()
        await asyncio.gather(*holders)
    assert sum((await blocked)["attempts"].values()) == _QUESTIONS_PER_RUN


async def test_evaluation_waits_out_saturated_tenant_admission_and_completes(
    concurrent_runs_harness, monkeypatch
) -> None:
    """Fails when an evaluation run, answer or verdict is lost because tenant admission stayed saturated for longer
    than one admission retry lasts (about 17 s before the evaluation retry scope waited longer)."""
    harness, provider = concurrent_runs_harness
    admission = _observe_refusals(monkeypatch)
    provider.answering.set()
    run_id = await _start_run(harness, "A")
    release = asyncio.Event()
    holders = await _hold_sessions(
        harness,
        connection._active_tenant_database_registry().settings.tenant_admission_limit,
        release,
        background=False,
    )
    try:
        with _quick_refusals(monkeypatch):
            work = asyncio.create_task(_process(harness, run_id))
            await _eventually(lambda: admission.refusals > 0)
            # The retry measures its deadline on this clock, so skipping 20 s of it stands for 20 s of refusals.
            admission.skipped_seconds = 20
            refused = admission.refusals
            await _eventually(lambda: admission.refusals >= refused + 3)
        assert not work.done()
        assert provider.requests == []
    finally:
        release.set()
        await asyncio.gather(*holders)
    run = await work
    assert run["status"] == "completed"
    attempts = [attempt for question in run["questions"] for attempt in question["candidate_attempts"]]
    assert [attempt["status"] for attempt in attempts] == ["completed"] * _QUESTIONS_PER_RUN
    assert [judge["verdict"]["verdict"] for attempt in attempts for judge in attempt["judge_attempts"]] == [
        "pass"
    ] * _QUESTIONS_PER_RUN


async def test_one_run_at_full_concurrency_leaves_a_chat_turn_and_page_loads_free(
    concurrent_runs_harness, monkeypatch
) -> None:
    """Fails when a single evaluation run at the default candidate and judge limits makes a live chat turn fail to
    persist its tool result, or makes a page load's agents list, conversation counts or conversation timeline wait out
    tenant admission and return 503."""
    harness, provider = concurrent_runs_harness
    monkeypatch.setattr(
        evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", config.EVALUATION_CANDIDATE_CONCURRENCY_LIMIT
    )
    monkeypatch.setattr(evals_endpoint, "EVALUATION_JUDGE_CONCURRENCY_LIMIT", config.EVALUATION_JUDGE_CONCURRENCY_LIMIT)
    # The pages a user opens: the agents list, the inbox counts and a conversation timeline.
    page_app = harness.client._transport.app
    page_app.include_router(agents_endpoint.router, prefix="/api/v1")
    page_app.include_router(conversations_endpoint.router, prefix="/api/v1")
    principal = page_app.dependency_overrides[get_current_principal]()
    page_app.dependency_overrides[get_current_user] = page_app.dependency_overrides[get_current_principal]
    created = await harness.run([f"S{number:02d}: six times seven?" for number in range(_PAGE_LOAD_QUESTIONS)])
    work = asyncio.create_task(_process(harness, created["id"]))
    # The run holds every candidate turn when the chat turn and the page loads start.
    await _eventually(lambda: provider.active["candidate"] == config.EVALUATION_CANDIDATE_CONCURRENCY_LIMIT)
    provider.answering.set()

    async def chat_turn() -> dict:
        async with tenant_context(harness.tenant):
            return await execute_agent_chat(
                request=BaseAgentRequest(
                    message="CHAT: check my attachments",
                    message_id=f"message_{uuid4().hex}",
                    stream=False,
                    origin_type="user_chat",
                ),
                id=harness.agent_id,
                current_user=principal,
                credentials=None,
            )

    chat = asyncio.create_task(chat_turn())
    timeline_conversation = None
    page_loads = 0

    async def load_pages() -> None:
        nonlocal page_loads, timeline_conversation
        while not (work.done() and chat.done()):
            if timeline_conversation is None:
                current = await harness.get(created["id"])
                timeline_conversation = next(
                    (
                        attempt["conversation_id"]
                        for question in current["questions"]
                        for attempt in question["candidate_attempts"]
                        if attempt["conversation_id"]
                    ),
                    None,
                )
            paths = ["/api/v1/agents", "/api/v1/conversations/counts"]
            if timeline_conversation is not None:
                paths.append(f"/api/v1/conversations/{timeline_conversation}/timeline")
            for response in await asyncio.gather(*(harness.client.get(path) for path in paths)):
                assert response.status_code == 200, f"{response.request.url}: {response.text}"
            page_loads += len(paths) == 3
            await asyncio.sleep(0.25)

    try:
        async with asyncio.timeout(420):
            await load_pages()
    except TimeoutError:
        pytest.fail(
            f"run done {work.done()}, chat done {chat.done()}, chat calls {provider.requests.count('candidate:CHAT')}"
        )
    run = await work
    chatted = await chat

    assert page_loads > 1
    assert chatted["run_status"] == "completed", chatted
    async with tenant_context(harness.tenant):
        parts = await ConversationPartReadStore(await get_database()).get_conversation_parts(chatted["conversation_id"])
    assert [(part.part_type, part.status) for part in parts if part.part_type == "tool_response"] == [
        ("tool_response", "completed")
    ]
    assert provider.peak["candidate"] == config.EVALUATION_CANDIDATE_CONCURRENCY_LIMIT
    assert run["status"] == "completed"
    attempts = [attempt for question in run["questions"] for attempt in question["candidate_attempts"]]
    assert [attempt["status"] for attempt in attempts] == ["completed"] * _PAGE_LOAD_QUESTIONS
