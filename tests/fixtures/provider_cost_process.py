"""One-shot process boundary for provider-cost outbox recovery tests."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import sqlalchemy as sa

from agentflow_core.budget.provider_dispatch_attempt import (
    HANDLER_PROVIDER_DISPATCH_ATTEMPT,
    PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
)
from agentflow_core.database.connection import close_database, tenant_context
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_USAGE
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from agentflow_core.tenant_models.tenant_llm_service import install_model_resolution
from agentflow_core.workers.outbox_handlers import register_default_outbox_handlers
from tests.fixtures.fake_llm import in_memory_tenant_llm


async def _responses_provider_crash(*, tenant: str, usage_event_key: str, **_kwargs: object) -> None:
    from agentflow_core.database.connection import get_database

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
            from agentflow_core.budget.funder_runtime import start_funder_runtime
            from agentflow_core.llm import litellm_service
            from agentflow_core.plugins.budget_context import BudgetContext

            payload = json.loads(payload_path.read_text())
            await start_funder_runtime()
            budget_context = BudgetContext.model_validate(payload["budget_context"])
            usage_event_key = str(payload["usage_event_key"])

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
                patch("agentflow_core.llm.providers.litellm_transport.litellm", mock_litellm),
                in_memory_tenant_llm(
                    credentials=ResolvedLiteLLMCredentials(
                        billing_scope_id="crash-test-provider", credential_version_id="crash-test-credential"
                    )
                ),
                patch("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", None),
                patch("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_USER", None),
                patch("agentflow_core.request_capture.record_llm_request_snapshot", new=AsyncMock()),
                patch("agentflow_core.observability.llmobs.start_llm_span", return_value=MagicMock()),
                patch("agentflow_core.observability.llmobs.annotate_llmobs_span"),
                patch("agentflow_core.observability.llmobs.finish_llm_span"),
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
    install_model_resolution()
    asyncio.run(_run(args.action, args.tenant, args.payload))


if __name__ == "__main__":
    main()
