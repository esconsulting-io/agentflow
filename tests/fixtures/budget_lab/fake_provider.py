"""Deterministic, cloud-free model provider for the budget lab."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from fastapi import FastAPI, Header, HTTPException

app = FastAPI(title="AgentFlow Budget Lab Provider")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def complete(
    x_budget_lab_outcome: str = Header(default="success"),
    x_budget_lab_latency_ms: int = Header(default=0, ge=0, le=30_000),
) -> dict[str, object]:
    if x_budget_lab_latency_ms:
        await asyncio.sleep(x_budget_lab_latency_ms / 1000)
    if x_budget_lab_outcome == "error":
        raise HTTPException(status_code=503, detail="deterministic provider failure")
    if x_budget_lab_outcome != "success":
        raise HTTPException(status_code=400, detail="unsupported deterministic outcome")
    total_cost = Decimal("0.00500000")
    return {
        "id": "budget-lab-completion",
        "model": "local/fixed-price",
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 10,
            "total_tokens": 20,
        },
        "cost": {
            "total_usd": format(total_cost, "f"),
            "pricing_version": "budget-lab-v1",
        },
    }
