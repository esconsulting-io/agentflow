"""Replay eval datasets through the agent HTTP API and measure latency/cost.

Hits the real /agent/{id}/chat endpoint (same as the frontend) so auth,
tool credentials, context aggregation, and persistence all behave identically
to production. Requires the agentflow server to be running.

Usage:
    python -m scripts.eval.run \
        --dataset eval_datasets/core_workflows.json \
        --tag baseline \
        --output eval_datasets/results.tsv
"""

import argparse
import asyncio
import json
import os
import sys
import time
import uuid

import httpx

from scripts.eval.models import EvalDataset, EvalRunResult

DEFAULT_BASE_URL = os.environ.get("AGENTFLOW_URL", "http://localhost:8000")
DEFAULT_AGENT_ID = os.environ.get("EVAL_AGENT_ID", "")


def _write_tsv_header(path: str) -> None:
    if os.path.exists(path):
        return
    with open(path, "w") as f:
        f.write("eval_id\tquality_score\tlatency_ms\tcost_usd\tstatus\tdescription\n")


def _append_tsv_row(path: str, result: EvalRunResult, description: str) -> None:
    with open(path, "a") as f:
        f.write(
            f"{result.eval_id}_t{result.turn_index}\t"
            f"0.000\t"
            f"{result.latency_ms:.0f}\t"
            f"{result.cost_usd:.6f}\t"
            f"{result.status}\t"
            f"{description}\n"
        )


def _append_run_log(path: str, result: EvalRunResult) -> None:
    with open(path, "a") as f:
        f.write(f"--- {result.eval_id}_t{result.turn_index} ---\n")
        f.write(f"model: {result.model}\n")
        f.write(f"tag: {result.tag}\n")
        f.write(f"user: {result.user_message}\n")
        f.write(f"tools_called: {', '.join(result.tool_calls) or 'none'}\n")
        f.write(f"response_length: {len(result.response)}\n")
        f.write(f"latency_ms: {result.latency_ms:.0f}\n")
        f.write(f"cost_usd: {result.cost_usd:.6f}\n")
        f.write(f"tokens_in: {result.tokens_in}\n")
        f.write(f"tokens_out: {result.tokens_out}\n")
        if result.error:
            f.write(f"error: {result.error}\n")
        f.write(f"response: {result.response}\n")
        f.write("---\n\n")


async def _replay_turn(
    client: httpx.AsyncClient,
    base_url: str,
    agent_id: str,
    conversation_id: str,
    user_message: str,
    eval_id: str,
    turn_index: int,
    tag: str,
    model_override: str | None,
    temperature_override: float | None,
    auth_token: str | None,
) -> EvalRunResult:
    """POST to the real chat endpoint and parse the response."""
    message_id = f"eval_msg_{uuid.uuid4().hex[:12]}"

    body: dict = {
        "message": user_message,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "stream": False,
        "verbose": True,
    }
    if model_override:
        body["model_override"] = model_override
    if temperature_override is not None:
        body["temperature_override"] = temperature_override

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    start = time.perf_counter()
    response_text = ""
    tool_calls: list[str] = []
    tokens_in = 0
    tokens_out = 0
    total_cost = 0.0
    model_used = model_override or ""
    error_msg: str | None = None

    try:
        resp = await client.post(
            f"{base_url}/agent/{agent_id}/chat",
            json=body,
            headers=headers,
            timeout=300.0,
        )

        if resp.status_code != 200:
            error_msg = f"HTTP {resp.status_code}: {resp.text[:500]}"
        else:
            data = resp.json()
            events = data.get("events", data if isinstance(data, list) else [])

            for event in events:
                etype = event.get("type", "")
                parent = event.get("parent_call_id")

                if etype == "start" and parent:
                    name = ""
                    content = event.get("content")
                    if isinstance(content, dict):
                        name = content.get("name", "")
                    if name:
                        tool_calls.append(name)

                elif etype == "end" and not parent:
                    content = event.get("content", {})
                    if isinstance(content, dict):
                        result = content.get("result", "")
                        if isinstance(result, str) and result:
                            response_text = result
                        tokens_in = content.get("input_tokens", 0) or 0
                        tokens_out = content.get("output_tokens", 0) or 0
                        total_cost = float(content.get("total_cost", 0) or 0)
                        models = content.get("models_used")
                        if isinstance(models, list) and models:
                            model_used = models[0]

                elif etype == "error":
                    content = event.get("content", {})
                    error_msg = content.get("error_message", str(content)) if isinstance(content, dict) else str(content)

    except httpx.TimeoutException:
        error_msg = "Request timed out (300s)"
    except Exception as exc:
        error_msg = str(exc)

    elapsed_ms = (time.perf_counter() - start) * 1000

    return EvalRunResult(
        eval_id=eval_id,
        turn_index=turn_index,
        user_message=user_message,
        response=response_text,
        tool_calls=list(dict.fromkeys(tool_calls)),
        latency_ms=elapsed_ms,
        cost_usd=total_cost,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=model_used,
        tag=tag,
        status="crash" if (error_msg and not response_text) else tag,
        error=error_msg,
    )


async def _resolve_agent_id(client: httpx.AsyncClient, base_url: str, agent_name: str) -> str:
    """Look up the agent_id by name from the database."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    db_url = os.environ.get("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/syncly")
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text("SELECT agent_id FROM agents WHERE name = :name LIMIT 1"),
                {"name": agent_name},
            )
            row = result.first()
            if row:
                return row[0]
    finally:
        await engine.dispose()
    raise ValueError(f"Agent '{agent_name}' not found in database")


async def main():
    parser = argparse.ArgumentParser(description="Replay eval datasets via agent HTTP API")
    parser.add_argument("--dataset", required=True, help="Path to eval dataset JSON")
    parser.add_argument("--model", default=None, help="Model override for replay")
    parser.add_argument("--temperature", type=float, default=None, help="Temperature override")
    parser.add_argument("--tag", default="baseline", help="Tag for this run")
    parser.add_argument("--output", default="results.tsv", help="Output TSV path")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="AgentFlow server URL")
    parser.add_argument("--agent-id", default=DEFAULT_AGENT_ID, help="Agent ID (UUID)")
    parser.add_argument("--agent-name", default="MainAgent", help="Agent name (resolved if --agent-id not set)")
    parser.add_argument("--auth-token", default=None, help="Bearer token (omit for dev bypass)")
    args = parser.parse_args()

    with open(args.dataset) as f:
        raw = json.load(f)
    datasets = [EvalDataset(**d) for d in raw] if isinstance(raw, list) else [EvalDataset(**raw)]

    run_log_path = args.output.replace(".tsv", "") + ".log"
    _write_tsv_header(args.output)

    async with httpx.AsyncClient() as client:
        agent_id = args.agent_id
        if not agent_id:
            agent_id = await _resolve_agent_id(client, args.base_url, args.agent_name)
        print(f"Server: {args.base_url} | Agent: {agent_id}")

        total_turns = 0
        total_errors = 0

        for ds in datasets:
            print(f"Replaying {ds.id} ({len(ds.turns)} turns)...")

            conversation_id = f"eval_{ds.id}_{uuid.uuid4().hex[:8]}"

            for i, turn in enumerate(ds.turns):
                result = await _replay_turn(
                    client=client,
                    base_url=args.base_url,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    user_message=turn.user_message,
                    eval_id=ds.id,
                    turn_index=i,
                    tag=args.tag,
                    model_override=args.model,
                    temperature_override=args.temperature,
                    auth_token=args.auth_token,
                )

                desc = turn.user_message[:60].replace("\t", " ")
                _append_tsv_row(args.output, result, f"{desc} - {args.tag}")
                _append_run_log(run_log_path, result)

                status_icon = "x" if result.error else "ok"
                tools_str = ",".join(result.tool_calls[:3]) or "-"
                print(f"  t{i}: [{status_icon}] {result.latency_ms:.0f}ms ${result.cost_usd:.4f} tools=[{tools_str}]")

                total_turns += 1
                if result.error:
                    total_errors += 1

    print(f"\nDone: {total_turns} turns, {total_errors} errors")
    print(f"Results: {args.output}")
    print(f"Run log: {run_log_path}")


if __name__ == "__main__":
    asyncio.run(main())
