"""Deliver an explicitly consented dashboard job through the product's sole run lifecycle."""

import argparse
import asyncio
import hashlib
import json
import os
import time
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from agentflow_core.evals.regression import ProductRunReceipt, product_scoring_receipt
from scripts.eval.product import ProductEvalClient

if TYPE_CHECKING:
    from scripts.eval.local_runner import DashboardClient, EvalJob


class ProductQueueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_origin: StrictStr
    auth_mode: Literal["user", "m2m"]
    agent_id: StrictStr
    question_set_ids: list[StrictStr] = Field(min_length=1, max_length=20)
    model_id: StrictStr
    judge_model_id: StrictStr
    max_cost_usd: StrictStr = Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
    consent_model_calls: Literal[True]

    @field_validator("consent_model_calls", mode="before")
    @classmethod
    def explicit_consent(cls, value: Any) -> bool:
        if value is not True:
            raise ValueError("Explicit model-call consent is required")
        return True

    @field_validator("api_origin", "agent_id", "model_id", "judge_model_id")
    @classmethod
    def exact(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("Use exact nonempty identifiers")
        return value

    @field_validator("question_set_ids")
    @classmethod
    def questions(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values) or any(not v or v != v.strip() for v in values):
            raise ValueError("Use unique exact question set identifiers")
        return values

    def request(self) -> dict[str, Any]:
        from decimal import Decimal

        if Decimal(self.max_cost_usd) <= 0 or self.consent_model_calls is not True:
            raise ValueError("An explicit positive cap and model-call consent are required")
        return {
            "agent_id": self.agent_id,
            "question_set_ids": self.question_set_ids,
            "candidates": [{"model_id": self.model_id, "reasoning": {"mode": "omitted"}}],
            "judge": {"model_id": self.judge_model_id, "reasoning": {"mode": "omitted"}},
            "max_cost_usd": self.max_cost_usd,
        }


async def _token(mode: str) -> str:
    from scripts.eval.auth import _resolve_eval_auth

    explicit = os.environ.get("EVAL_PRODUCT_TOKEN")
    if explicit:
        return explicit
    async with httpx.AsyncClient() as client:
        auth = await _resolve_eval_auth(client, argparse.Namespace(auth_mode=mode))
    if not auth.token:
        raise ValueError("Configure the effective human product credential")
    # Tenant/user headers do not establish signed delegation and are deliberately not forwarded.
    return auth.token


def execute_product_job(dashboard: "DashboardClient", job: "EvalJob", *, poll_seconds: float = 5) -> None:
    execution = dashboard.product_execution(job.id)
    product = None

    def update(state: str, **fields: Any) -> None:
        nonlocal execution
        execution = dashboard.update_product_execution(job, state=state, **fields)

    try:
        if not job.claim_token:
            raise ValueError("The compatible worker claim is required")
        config = ProductQueueInput.model_validate(job.config["product"])
        body = config.request()
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        trusted_origin = os.environ.get("EVAL_PRODUCT_API_ORIGIN") or os.environ.get("EVAL_RUNNER_FORCE_BASE_URL")
        if not trusted_origin or trusted_origin != config.api_origin or execution["api_origin"] != trusted_origin:
            raise ValueError("The queued origin must match the operator-approved product API origin")
        if digest != execution["request_sha256"] or execution["idempotency_key"] != "dashboard:" + job.id:
            raise ValueError("The approved product request identity changed")
        if execution["cancel_requested"] and execution["state"] == "pending":
            update("cancelled")
            return
        product = ProductEvalClient(config.api_origin, asyncio.run(_token(config.auth_mode)))
        request_path = "requests/" + quote(execution["idempotency_key"], safe="")
        profile = product.request("GET", request_path)
        identity = {key: profile[key] for key in ("authority_sha256", "owner_user_id", "tenant_name")}
        if any(execution[key] is not None and execution[key] != value for key, value in identity.items()):
            raise ValueError("Recovery requires the original effective human authority")
        known_id = execution["product_run_id"]
        if known_id is not None and profile["run_id"] != known_id:
            raise ValueError("The retained product run identity changed")
        if execution["cancel_requested"] or profile["cancel_requested"]:
            stopped = product.request("POST", request_path + "/cancel")
            known_id = stopped["run_id"]
            if known_id is None:
                update("cancelled", **identity)
                return
        if known_id is None:
            if profile["run_id"] is None and execution["state"] == "pending":
                preflight = product.request("POST", "runs/preflight", body=body)
                if preflight.get("budget_status") != "available" or preflight.get("max_cost_usd") is None:
                    raise ValueError("Product budget preflight did not admit the approved cap")
            update("dispatching", **identity)
            accepted = product.request("POST", "runs", body=body, key=execution["idempotency_key"])
            known_id = accepted["id"]
            if profile["run_id"] is not None and profile["run_id"] != known_id:
                raise ValueError("Recovered acceptance does not match the approved request")
            update("accepted", product_run_id=known_id, **identity)
        started = time.monotonic()
        while True:
            execution = dashboard.product_execution(job.id)
            if execution["cancel_requested"]:
                stopped = product.request("POST", request_path + "/cancel")
                if stopped["run_id"] != known_id:
                    raise ValueError("Cancellation receipt changed the accepted run")
            run = product.request("GET", "runs/" + quote(known_id, safe=""))
            if run["id"] != known_id:
                raise ValueError("Product run response identity changed")
            state = run["status"]
            if state == "completed":
                receipt = product_scoring_receipt(ProductRunReceipt.model_validate(run), candidate_position=0)
                result = receipt.model_dump(mode="json")
                result["schema_version"] = 1
                for question in result["questions"]:
                    del question["reasoning"]
                    del question["judge_reasoning"]
                update("completed", product_run_id=known_id, result=result, **identity)
                return
            if state not in {"queued", "running", "failed", "cancelled"}:
                raise ValueError("Unknown product run state")
            update(state, product_run_id=known_id, **identity)
            if state in {"failed", "cancelled"}:
                return
            if time.monotonic() - started > 3600:
                raise TimeoutError("Product run remains pending; recover this same request")
            time.sleep(poll_seconds)
    except (ValueError, KeyError, TimeoutError, httpx.HTTPError) as exc:
        if (
            isinstance(exc, httpx.HTTPStatusError)
            and exc.response.status_code == 409
            and "/product-execution" in str(exc.request.url)
        ):
            return  # A reclaimed worker cannot mutate the new worker's delivery.
        update(
            execution["state"],
            job_status="failed",
            error_message=(
                f"Product delivery needs attention ({type(exc).__name__}); "
                "recover the same job after correcting authorization or transport."
            ),
        )
    finally:
        if product is not None:
            product.close()
