"""One-shot process boundary for provider-cost outbox recovery tests."""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import sqlalchemy as sa

from framework.billing.provider_dispatch_attempt import (
    HANDLER_PROVIDER_DISPATCH_ATTEMPT,
    PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
)
from framework.database.connection import close_database, tenant_context
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE, register_default_outbox_handlers
from framework.services.outbox_service import drain_outbox, enqueue_outbox
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials


async def _responses_provider_crash(*, tenant: str, usage_event_key: str, **_kwargs: object) -> None:
    from framework.database.connection import get_database

    database = await get_database()
    async with database.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT attempt_id AS id, phase FROM provider_attempt_evidence
                    WHERE tenant_name = :tenant AND usage_event_key = :usage_event_key
                    """
                    ),
                    {
                        "tenant": tenant,
                        "usage_event_key": usage_event_key,
                    },
                )
            )
            .mappings()
            .all()
        )
    if len(rows) != 1 or rows[0]["phase"] != "dispatchable":
        raise RuntimeError("Responses provider was reached without exactly one dispatchable durable intent")
    print(f"armed={rows[0]['id']}", flush=True)
    os._exit(92)


async def _run(action: str, tenant: str, payload_path: Path | None) -> None:
    async with tenant_context(tenant):
        register_default_outbox_handlers()
        if action == "enqueue":
            if payload_path is None:
                raise ValueError("enqueue requires --payload")
            payload = json.loads(payload_path.read_text())
            await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload, apply_inline=False)
            print("enqueued")
        elif action == "arm-dispatch-crash":
            if payload_path is None:
                raise ValueError("arm-dispatch-crash requires --payload")
            payload = json.loads(payload_path.read_text())
            # Simulate a pending old-release v2 intent during rolling upgrade.
            # New attempts use retained evidence, not this legacy recovery job.
            outbox_id = await enqueue_outbox(
                HANDLER_PROVIDER_DISPATCH_ATTEMPT,
                {
                    "schema_version": PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
                    "phase": "dispatchable",
                    "tenant_id": tenant,
                    "usage_event_key": str(payload["usage_event_key"]),
                    "budget_reservation_release": payload.get("budget_reservation_release"),
                    "dispatch_evidence": dict(payload["dispatch_evidence"]),
                },
                apply_inline=False,
            )
            print(f"armed={outbox_id}", flush=True)
            # A hard exit: no atexit hooks, no cancellation, no flush of any
            # in-memory accounting. Only what is already durable survives.
            os._exit(91)
        elif action == "responses-dispatch-crash":
            if payload_path is None:
                raise ValueError("responses-dispatch-crash requires --payload")
            from framework.budget.context import BudgetContext
            from framework.budget.funder_runtime import start_funder_runtime
            from framework.llm import litellm_service

            payload = json.loads(payload_path.read_text())
            await start_funder_runtime()
            budget_context = BudgetContext.model_validate(payload["budget_context"])
            usage_event_key = str(payload["usage_event_key"])
            reservations = litellm_service._BudgetReservationBundle(
                tenant=litellm_service._BudgetReservation("tenant-budget", Decimal("0.25"))
            )

            async def _crash_from_provider(**kwargs: object) -> None:
                await _responses_provider_crash(
                    tenant=tenant,
                    usage_event_key=usage_event_key,
                    **kwargs,
                )

            mock_litellm = MagicMock()
            mock_litellm.aresponses = AsyncMock(side_effect=_crash_from_provider)
            mock_litellm.token_counter.return_value = 20
            with (
                patch.object(litellm_service, "_litellm_any", mock_litellm),
                patch.object(
                    litellm_service,
                    "resolve_tenant_model",
                    new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini")),
                ),
                patch.object(
                    litellm_service,
                    "resolve_tenant_litellm_credentials",
                    new=AsyncMock(
                        return_value=ResolvedLiteLLMCredentials(
                            billing_scope_id="crash-test-provider", credential_version_id="crash-test-credential"
                        )
                    ),
                ),
                patch.object(
                    litellm_service,
                    "check_and_reserve_tenant_capacity",
                    new=AsyncMock(return_value=reservations),
                ),
                patch.object(litellm_service, "_prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
                patch.object(litellm_service, "_adjust_budget_counter_with_retry_or_raise", new=AsyncMock()),
                patch.object(litellm_service, "record_llm_request_snapshot", new=AsyncMock()),
                patch.object(litellm_service, "start_llm_span", return_value=MagicMock()),
                patch.object(litellm_service, "annotate_llmobs_span"),
                patch.object(litellm_service, "finish_llm_span"),
            ):
                await litellm_service.LiteLLMService().create_response(
                    messages=[{"role": "user", "content": "verify dispatch ordering"}],
                    model="openai/gpt-5.4-mini",
                    temperature=0.7,
                    stream=False,
                    tenant_id=tenant,
                    context=SimpleNamespace(budget_context=budget_context),
                    response_metadata={},
                    usage_event_key=usage_event_key,
                )
        else:
            print(f"drained={await drain_outbox(limit=1)}")
    await close_database()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=("enqueue", "drain", "arm-dispatch-crash", "responses-dispatch-crash"),
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--payload", type=Path)
    args = parser.parse_args()
    asyncio.run(_run(args.action, args.tenant, args.payload))


if __name__ == "__main__":
    main()
