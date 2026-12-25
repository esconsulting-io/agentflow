"""How long a dispatched call holds budget, on disposable PostgreSQL and real Redis.

A hold is the call's admission estimate. It must be replaced by the settled charge
when the call settles, released at $0 when the provider provably refused the call,
and bounded in time when the charge stays unknown. Provider responses come from a
local HTTP server driven through real LiteLLM, or from a recorded OpenRouter reply.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import uuid

from aiohttp import web
import httpx
import litellm
import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_runtime
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_admission import admit_prepared_attempt
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_delivery import deliver_funder_events, expire_unknown_holds
from agentflow_core.budget.funder_rebuild import rebuild_funder
from agentflow_core.budget.funder_reconciliation import reconcile_funder
from agentflow_core.budget.provider_dispatch_attempt import (
    arm_provider_dispatch_attempt,
    record_provider_dispatch_unknown,
)
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.http_client import close_shared_http_client
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from agentflow_core.workers import funder_recovery_worker as worker
from tests.fixtures.budget_expiry import paused_expiry_snapshot
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_recovery import expire_operator_lease, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

GENERATION = json.loads(
    (Path(__file__).parents[1] / "fixtures/provider_responses/openrouter_generation_lookup.json").read_text()
)
DAY = 24 * 3600


async def admitted(sessions, authority, fence, context, *, model="openai/gpt-5.4-mini", age=timedelta(0)):
    """A human call that passed real funder + user admission, dispatched ``age`` ago."""
    now = datetime.now(timezone.utc)
    provider = model.split("/", 1)[0]
    snapshot = AttemptPriceSnapshot(
        provider=provider,
        model_name=model,
        operation="chat_completion",
        currency="USD",
        pricing_source="qa-captured-card",
        source_reference=str(uuid.uuid4()),
        source_version="1",
        source_effective_at=now,
        source_digest="a" * 64,
        request_dimensions={},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal(1000000),
                unit_price=Decimal(1),
                rate_entry_id=str(uuid.uuid4()),
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("1"),
    )
    attempt = await arm_provider_dispatch_attempt(
        tenant_id="budget-disposable",
        usage_event_key=uuid.uuid4().hex,
        now=now - age,
        dispatch_evidence={
            "funding": AttemptFundingEvidence(
                tenant_id="budget-disposable", captured_at=now, context=context, user_id="qa", principal_type="human"
            ).model_dump(mode="json", by_alias=True),
            "provider": provider,
            "model_name": model,
            "requested_model_name": model,
            "resolved_model_name": model,
            "operation": "chat_completion",
            "installation_id": None,
            "billing_scope_id": "local-development",
            "credential_version_id": "local-development",
            "principal_type": "human",
            "request_digest": "b" * 64,
            "price_snapshot": snapshot.to_payload(),
        },
    )
    await admit_prepared_attempt(sessions, authority, attempt, fence)
    return attempt


async def exposure(authority, fence):
    funder = await authority.read(fence)
    _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
        UserCounter(fence.shard, fence.period_start, "qa")
    )
    return funder.settled_usd, funder.reserved_usd, funder.active_attempts, user_settled, user_reserved


async def phases(sessions):
    async with sessions() as session:
        return (await session.scalars(sa.text("SELECT phase FROM provider_attempt_evidence ORDER BY created_at"))).all()


async def test_settled_call_replaces_its_hold_before_returning_and_worker_replay_never_double_counts(monkeypatch):
    """Defect: a settled call kept its full hold until the next delivery poll (~60 s), so a
    stalled delivery worker exhausted caps with holds for calls that had already settled."""
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        attempts = [await admitted(sessions, authority, fence, context) for _ in range(5)]
        assert await exposure(authority, fence) == (0, 5, 5, 0, 5)

        # No delivery worker runs: each settlement alone must swap hold for charge.
        await asyncio.gather(*(record(attempt) for attempt in attempts[:4]))
        assert await exposure(authority, fence) == (Decimal("1.00"), 1, 1, Decimal("1.00"), 1)

        # The process loses the Redis reply after applying it: the committed event
        # stays unacknowledged, and the restarted worker's replay changes nothing.
        settle = authority.settle

        async def lost_reply(*args):
            await settle(*args)
            raise AuthorityUnavailable("injected lost reply after Redis commit")

        monkeypatch.setattr(authority, "settle", lost_reply)
        await record(attempts[4])
        monkeypatch.setattr(authority, "settle", settle)
        assert await exposure(authority, fence) == (Decimal("1.25"), 0, 0, Decimal("1.00"), 1)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_delivery_events SET next_retry_at=now()"))
            await session.commit()
        counts = await asyncio.gather(
            *(deliver_funder_events(sessions, authority, tenant_id="budget-disposable") for _ in range(2))
        )
        assert sorted(counts) == [0, 1]
        assert await exposure(authority, fence) == (Decimal("1.25"), 0, 0, Decimal("1.25"), 0)
        async with sessions() as session:
            acknowledged = await session.execute(
                sa.text("SELECT count(delivered_generation), count(*) FROM funder_delivery_events")
            )
        assert acknowledged.one() == (5, 5)
        assert await reconcile_funder(sessions, authority, fence) == "matched"


@asynccontextmanager
async def provider_server():
    """Answer each request with the scripted response of the current case."""
    script: dict = {}
    closing = asyncio.Event()

    async def handle(request: web.Request) -> web.StreamResponse:
        await request.read()
        kind, value = script["response"]
        if kind == "status":
            return web.json_response({"error": {"message": "scripted", "code": value}}, status=value)
        if kind == "hang":
            await asyncio.wait_for(closing.wait(), timeout=value)
            return web.json_response({})
        stream = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        chunk = {"id": "gen-1", "object": "chat.completion.chunk", "created": 1, "model": "m"}
        if kind == "stream_error_after_text":
            delta = {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"}}]}
            await stream.write(f"data: {json.dumps(delta)}\n\n".encode())
        error = {**chunk, "error": {"code": value, "message": "upstream"}, "choices": [{"index": 0, "delta": {}}]}
        await stream.write(f"data: {json.dumps(error)}\n\ndata: [DONE]\n\n".encode())
        return stream

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield script, f"http://127.0.0.1:{port}"
    finally:
        closing.set()
        await runner.cleanup()


async def provider_error(base_url: str, model: str, *, stream: bool) -> BaseException:
    """Drive real LiteLLM the way chat dispatch does: through its HTTP client, open, then read the stream."""
    try:
        request_client = litellm_transport.shared_request_client(
            path="chat_completion",
            model=model,
        )
        client_kwargs = {"client": request_client} if request_client is not None else {}
        with pytest.raises(Exception) as caught:  # noqa: PT011 - the exception is the evidence under test
            response = await litellm.acompletion(
                model=model,
                messages=[{"role": "user", "content": "hi"}],
                stream=stream,
                api_base=base_url,
                api_key="sk-test",
                num_retries=0,
                timeout=1,
                max_tokens=8,
                **client_kwargs,
            )
            if stream:
                async for _chunk in response:
                    pass
        return caught.value
    finally:
        await close_shared_http_client()


# Every row names the provider response and whether it proves nothing was charged.
PROVIDER_RESPONSES = [
    ("openrouter/deepseek/deepseek-v4-flash", False, ("status", 404), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 400), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 401), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 402), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 403), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 413), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 422), "rejected"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 429), "rejected"),
    ("openai/gpt-5.4-mini", False, ("status", 404), "rejected"),
    ("anthropic/claude-sonnet-4-5", True, ("status", 404), "rejected"),
    ("gemini/gemini-3.5-flash-lite", True, ("status", 429), "rejected"),
    # LiteLLM labels an OpenAI HTTP 500 as BadRequestError: the class is not evidence.
    ("openai/gpt-4o-mini", True, ("status", 500), "unknown"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("status", 408), "unknown"),
    ("openrouter/deepseek/deepseek-v4-flash", False, ("status", 502), "unknown"),
    ("anthropic/claude-sonnet-4-5", True, ("status", 529), "unknown"),
    # The same 400 code inside an accepted stream arrives after the provider took the call.
    ("openrouter/deepseek/deepseek-v4-flash", True, ("stream_error", 400), "unknown"),
    ("openrouter/deepseek/deepseek-v4-flash", True, ("stream_error_after_text", 400), "unknown"),
    ("openrouter/deepseek/deepseek-v4-flash", False, ("hang", 30), "unknown"),
]


async def test_only_a_provider_refusal_status_releases_a_dispatched_hold_at_zero(monkeypatch):
    """Defect: every provider error after dispatch except AuthenticationError (e.g. a 404
    model-not-found) kept its hold for the rest of the month; and trusting LiteLLM's class
    names would release calls the provider may have billed (5xx, errors inside a stream)."""
    async with (
        recovery_stack(monkeypatch) as (sessions, _, context, fence, authority),
        provider_server() as (script, base_url),
    ):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        outcomes = []
        for model, stream, response, _expected in PROVIDER_RESPONSES:
            script["response"] = response
            error = await provider_error(base_url, model, stream=stream)
            attempt = await admitted(sessions, authority, fence, context)
            before = (await authority.read(fence)).reserved_usd
            await usage_recording.record_provider_attempt_failure(
                tenant_id=attempt.tenant_id,
                context=None,
                model="openai/gpt-5.4-mini",
                usage_event_key=attempt.usage_event_key,
                duration_ms=10,
                error_type=type(error).__name__,
                operation="chat_completion",
                stream=stream,
                reasoning_effort=None,
                provider_started=True,
                no_spend_proven=llm.provider_rejection_proves_no_spend(error),
                provider_dispatch_attempt=attempt,
            )
            async with sessions() as session:
                phase = await session.scalar(
                    sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id=:id"),
                    {"id": attempt.attempt_id},
                )
            released = before - (await authority.read(fence)).reserved_usd
            outcomes.append((model, stream, response, phase, released))
        assert outcomes == [
            (model, stream, response, expected, Decimal(1) if expected == "rejected" else 0)
            for model, stream, response, expected in PROVIDER_RESPONSES
        ]
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd) == (0, 7)


async def test_recovery_fences_a_paused_admission_after_redis_reservation(monkeypatch):
    from agentflow_core.budget.funder_delivery import recover_funder_reservations

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        reserve = authority.reserve

        async def recover_before_dispatch(*args, **kwargs):
            result = await reserve(*args, **kwargs)
            assert await recover_funder_reservations(sessions, tenant_id="budget-disposable") == 1
            return result

        monkeypatch.setattr(authority, "reserve", recover_before_dispatch)
        with pytest.raises(ValueError, match="Cannot enroll a terminal"):
            await admitted(sessions, authority, fence, context, age=timedelta(minutes=10))
        assert await phases(sessions) == ["rejected"]
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert await exposure(authority, fence) == (0, 0, 0, 0, 0)
        assert await recover_funder_reservations(sessions, tenant_id="budget-disposable") == 0
        assert await reconcile_funder(sessions, authority, fence) == "matched"


async def test_unknown_charge_is_estimated_once_then_corrected_by_the_late_receipt(monkeypatch):
    """Concurrent expiry, rebuild, and a late receipt preserve the single effective budget charge."""
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        old = await admitted(sessions, authority, fence, context, age=timedelta(hours=25))
        recent = await admitted(sessions, authority, fence, context)
        incomplete = {
            "input_tokens": 20,
            "output_tokens": 2,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "source": "provider",
        }
        for attempt in (old, recent):
            await record_provider_dispatch_unknown(attempt, reason="APIConnectionError", incomplete_usage=incomplete)
            await record_provider_dispatch_unknown(attempt, reason="APIConnectionError", incomplete_usage=incomplete)
        async with sessions() as session:
            observations = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT payload -> 'observed_usage' FROM provider_attempt_transitions WHERE phase='unknown'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert observations == [{**incomplete, "complete": False}] * 2
        assert await exposure(authority, fence) == (0, 2, 2, 0, 2)

        worker._authority.set(authority)
        async with paused_expiry_snapshot(sessions, database) as gate:
            stale = asyncio.create_task(
                expire_unknown_holds(
                    gate.sessions, tenant_id="budget-disposable", hold_seconds=DAY, provider_batch_hold_seconds=3 * DAY
                )
            )
            try:
                await gate.wait_until_blocked()
                runs = await asyncio.gather(
                    *(worker.handle_funder_reservation_recovery("budget-disposable", {}) for _ in range(3))
                )
                await gate.release()
                assert sum(run["unknown_holds_expired"] for run in runs) + await stale == 1
            finally:
                await gate.release()
                await asyncio.gather(stale, return_exceptions=True)
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert (
            await expire_unknown_holds(
                sessions, tenant_id="budget-disposable", hold_seconds=DAY, provider_batch_hold_seconds=3 * DAY
            )
            == 0
        )
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 0
        assert await exposure(authority, fence) == (1, 1, 1, 1, 1)
        assert await phases(sessions) == ["unknown", "unknown"]
        async with sessions() as session:
            audit = (
                await session.execute(
                    sa.text(
                        "SELECT attempt_id::text, budget_charge_usd, estimated_ceiling "
                        "FROM funder_delivery_events WHERE kind=:kind"
                    ),
                    {"kind": "expire"},
                )
            ).all()
        assert audit == [(old.attempt_id, 1, True)]
        assert await reconcile_funder(sessions, authority, fence) == "matched"
        await expire_operator_lease(sessions)
        fence = await rebuild_funder(sessions, authority, fence, actor="qa", reason="replay an expired hold")
        assert await exposure(authority, fence) == (1, 1, 1, 1, 1)

        await record(old)
        assert await exposure(authority, fence) == (Decimal("0.25"), 1, 1, Decimal("0.25"), 1)
        assert await phases(sessions) == ["settled", "unknown"]
        assert await reconcile_funder(sessions, authority, fence) == "matched"


@pytest.mark.parametrize("provider_total", [GENERATION["data"]["total_cost"], 0], ids=["fractional", "integer-zero"])
async def test_unknown_openrouter_charge_settles_from_its_recorded_generation(monkeypatch, provider_total):
    """Defect: an OpenRouter call that lost its cost receipt stayed unknown although
    OpenRouter records the exact cost of every generation, even after its hold expired."""
    from tests.integration.test_durable_attempt_evidence import defer_usage_projection

    defer_usage_projection(monkeypatch)
    generation_id = GENERATION["data"]["id"]
    requests = []

    async def generation(request: web.Request) -> web.Response:
        requests.append((request.query.get("id"), request.headers.get("Authorization")))
        if request.query.get("id") != generation_id:
            return web.json_response({"error": {"message": "Generation not found", "code": 404}}, status=404)
        return web.Response(
            text=json.dumps({"data": {**GENERATION["data"], "total_cost": provider_total}}),
            content_type="application/json",
        )

    app = web.Application()
    app.router.add_get("/api/v1/generation", generation)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base_url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/api/v1"  # type: ignore[union-attr]

    from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
    from agentflow_core.workers import unknown_holds
    from agentflow_core.workers.unknown_holds import settle_unknown_from_openrouter

    async def credentials(tenant_id, model, **_):
        assert (tenant_id, model) == ("budget-disposable", "openrouter/deepseek/deepseek-v4-flash")
        return ResolvedLiteLLMCredentials(
            params={"api_key": "sk-or-test", "base_url": base_url}, credential_version_id="local-development"
        )

    monkeypatch.setattr(unknown_holds, "resolve_tenant_litellm_credentials", credentials)
    try:
        async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
            monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
            model = "openrouter/deepseek/deepseek-v4-flash"
            found = await admitted(sessions, authority, fence, context, model=model, age=timedelta(hours=25))
            missing = await admitted(sessions, authority, fence, context, model=model)
            found.observe_provider_generation(generation_id)
            missing.observe_provider_generation("gen-never-recorded")
            for attempt in (found, missing):
                await record_provider_dispatch_unknown(attempt, reason="ProviderCostReceiptMissingError")
            assert (
                await expire_unknown_holds(
                    sessions, tenant_id="budget-disposable", hold_seconds=DAY, provider_batch_hold_seconds=3 * DAY
                )
                == 1
            )
            assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
            assert await exposure(authority, fence) == (1, 1, 1, 1, 1)

            if provider_total == 0:
                # If the ledger write fails, the operator sees zero settlements and the estimate survives.
                from agentflow_core.llm.billing import usage_recording

                async def unavailable_outbox(*args, **kwargs):
                    raise RuntimeError("simulated outbox failure")

                with monkeypatch.context() as patch:
                    patch.setattr(usage_recording, "enqueue_outbox_in_session", unavailable_outbox)
                    assert (
                        await settle_unknown_from_openrouter(sessions, authority.redis, tenant_id="budget-disposable")
                        == 0
                    )
                assert await phases(sessions) == ["unknown", "unknown"]
                assert await exposure(authority, fence) == (1, 1, 1, 1, 1)
                # Advance past this attempt's lookup backoff so the next poll retries only it.
                await authority.redis.delete(f"agentflow:budget:generation-lookup:{found.attempt_id}")

            assert await settle_unknown_from_openrouter(sessions, authority.redis, tenant_id="budget-disposable") == 1
            # A still-missing generation is not asked for again inside its retry interval.
            assert await settle_unknown_from_openrouter(sessions, authority.redis, tenant_id="budget-disposable") == 0
            expected_lookups = [generation_id, "gen-never-recorded"]
            if provider_total == 0:
                expected_lookups.append(generation_id)
            assert sorted(requests) == sorted((lookup, "Bearer sk-or-test") for lookup in expected_lookups)
            charge = Decimal(str(provider_total))
            assert await exposure(authority, fence) == (charge, 1, 1, charge, 1)
            assert await phases(sessions) == ["settled", "unknown"]
            async with sessions() as session:
                payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            event = LlmUsageOutboxPayload.decode(payload)
            assert (event.usage_event_key, event.total_cost_usd, event.success, event.error_type) == (
                found.usage_event_key,
                charge,
                False,
                "ProviderCostReceiptMissingError",
            )
            assert event.execution_charge is not None
            assert (event.execution_charge.source, event.execution_charge.source_reference) == (
                "provider_receipt",
                generation_id,
            )
            from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session

            async with sessions() as session:
                # Apply the real usage writer twice, as a replayed durable outbox delivery does.
                assert await insert_llm_usage_event_in_session(session, event) is True
                await session.commit()
                assert await insert_llm_usage_event_in_session(session, event) is False
                ledger = (
                    await session.execute(
                        sa.text("SELECT usage_event_key,total_cost_usd,success,error_type FROM llm_usage_events")
                    )
                ).all()
                assert ledger == [(found.usage_event_key, charge, False, "ProviderCostReceiptMissingError")]
                financial_events = (
                    await session.execute(
                        sa.text(
                            "SELECT kind,budget_charge_usd,estimated_ceiling FROM funder_delivery_events "
                            "WHERE attempt_id=:attempt ORDER BY sequence"
                        ),
                        {"attempt": uuid.UUID(found.attempt_id)},
                    )
                ).all()
                # The immutable estimate remains auditable; the late exact outcome supersedes it.
                assert financial_events == [("expire", Decimal(1), True), ("settle", charge, False)]
            assert await exposure(authority, fence) == (charge, 1, 1, charge, 1)
            assert await reconcile_funder(sessions, authority, fence) == "matched"
    finally:
        await runner.cleanup()


async def test_native_encoding_failure_releases_hold_without_sending_http(monkeypatch):
    from agentflow_core.llm.providers.anthropic import AnthropicChatAdapter
    from agentflow_core.llm.providers.chat import ChatRequest
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    def unexpected_send(_request):
        pytest.fail("Invalid native request reached the network")

    async with (
        recovery_stack(monkeypatch) as (sessions, _, context, fence, authority),
        httpx.AsyncClient(transport=httpx.MockTransport(unexpected_send)) as client,
    ):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        model = "anthropic/claude-sonnet-4-6"
        attempt = await admitted(sessions, authority, fence, context, model=model)
        assert (await authority.read(fence)).reserved_usd == 1
        request = ChatRequest(
            model=model,
            parameters={"api_key": "test-only", "messages": [], "max_tokens": 1, "seed": 11},
            client=client,
        )
        with pytest.raises(ProviderRequestNotSent, match="Unsupported Anthropic request parameters: seed") as raised:
            await AnthropicChatAdapter().complete(request)
        await usage_recording.record_provider_attempt_failure(
            tenant_id=attempt.tenant_id,
            context=None,
            model=model,
            usage_event_key=attempt.usage_event_key,
            duration_ms=0,
            error_type=type(raised.value).__name__,
            operation="chat_completion",
            provider_started=True,
            no_spend_proven=llm.provider_rejection_proves_no_spend(raised.value),
            provider_dispatch_attempt=attempt,
        )
        state = await authority.read(fence)
        assert (state.reserved_usd, state.settled_usd) == (0, 0)
