"""Daily provider cost checks for installation-owned billing account mappings."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from agentflow_core.billing.provider_reconciliation import compare_day, provider_billing_headers
from agentflow_core.config.settings import settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.utils.http_client import create_http_client

JOB_TYPE = "provider_cost_reconciliation_daily"
ScopeId = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S(?:.*\S)?$")]
logger = get_logger()


class BillingScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    tenant: ScopeId
    billing_scope_id: ScopeId
    provider: Literal["openai", "anthropic", "bedrock"]
    provider_scope: ScopeId
    alert_threshold_percent: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


@lru_cache(maxsize=1)
def _installation_scopes(location: str) -> dict[str, list[BillingScope]]:
    scopes = TypeAdapter(list[BillingScope]).validate_json(Path(location).read_bytes())
    if len({(s.provider, s.provider_scope) for s in scopes}) != len(scopes) or len(
        {(s.tenant, s.provider, s.billing_scope_id) for s in scopes}
    ) != len(scopes):
        raise ValueError("Each provider account must map to exactly one tenant ledger scope and vice versa")
    by_tenant: dict[str, list[BillingScope]] = {}
    for scope in scopes:
        by_tenant.setdefault(scope.tenant, []).append(scope)
    return by_tenant


def configured_scopes(tenant: str) -> list[BillingScope]:
    location = settings.AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE
    return _installation_scopes(location).get(tenant, []) if location is not None else []


async def reconcile_daily_provider_costs(tenant: str, config: dict[str, Any]) -> dict[str, Any]:
    if config:
        raise ValueError("Provider billing scope mappings are installation-owned")
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    reports = []
    failures = 0
    for scope in configured_scopes(tenant):
        try:
            async with create_http_client(headers=provider_billing_headers(scope.provider)) as client:
                report = await compare_day(client, day=day, **scope.model_dump())
        except Exception as exc:  # noqa: BLE001 - isolate independent provider reads and fail the occurrence below
            # Independent provider accounts must still be checked if another provider is unavailable.
            failures += 1
            logger.error(
                "Provider billing comparison failed",
                event="billing.provider_reconciliation_failed",
                data={
                    "tenant": tenant,
                    "provider": scope.provider,
                    "billing_scope_id": scope.billing_scope_id,
                    "day": day.isoformat(),
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            continue
        reports.append(report)
        if report["alert"]:
            safe_increment("billing.provider_reconciliation.alert", tags=[f"provider:{scope.provider}"])
        log = logger.warning if report["alert"] else logger.info
        log("Daily provider billing comparison", event="billing.provider_reconciliation", data=report)
    if failures:
        raise RuntimeError(f"{failures} provider billing comparison(s) failed for {day}")
    return {"day": day.isoformat(), "reports": reports}
