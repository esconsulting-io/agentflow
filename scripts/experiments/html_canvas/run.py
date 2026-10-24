"""Opt-in canvas benchmark for an isolated local tenant; no production quality gate."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import random
import statistics
import time
from urllib.parse import urlsplit

import litellm

from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from framework.context.tool_context import service_principal_context
from framework.database.connection import close_database, tenant_context
from framework.llm.http_client import close_shared_http_client
from framework.llm.litellm_service import LiteLLMService, close_llm_counter_redis
from framework.llm.model_registry import background_reasoning_for_model
from framework.models.core_models import LLMParams
from framework.security.redaction import redact_text
from framework.utils.redis_pool import close_shared_redis
from tools.internal.html_canvas import (
    _HTML_CANVAS_SCHEMA,
    _base_llm_config,
    _html_canvas_prompt,
    _repair_prompt,
)

HERE = Path(__file__).resolve().parent


async def generate(service: LiteLLMService, prompt: str, model: str, calls: list[dict]) -> dict:
    config = {**_base_llm_config(), "model": model, "response_format": _HTML_CANVAS_SCHEMA}
    params = LLMParams.from_config(config=config, messages=[{"role": "user", "content": prompt}], stream=False)
    started = time.perf_counter()
    call: dict = {"model": model, "usage": None, "elapsed_seconds": None}
    calls.append(call)
    try:
        response = await service.create_chat_completion(
            messages=params.messages,
            model=params.model,
            temperature=params.temperature,
            max_tokens=config["max_tokens"],
            response_format=params.response_format,
            stream=False,
            reasoning=background_reasoning_for_model(params.model),
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
            allow_model_policy_fallback=False,
        )
        call["usage"] = response.usage.model_dump() if response.usage is not None else None
        parsed = json.loads(response.choices[0].message.content)
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object")
        return parsed
    finally:
        call["elapsed_seconds"] = round(time.perf_counter() - started, 3)


async def run_sample(service: LiteLLMService, case: dict, variant: str, model: str, repeat: int) -> dict:
    prompt = (
        (HERE / "baseline-prompt.txt")
        .read_text()
        .format(brief=case["brief"], source_context=case["source_context"], style_hint=case["style_hint"])
        if variant == "baseline"
        else _html_canvas_prompt(
            brief=case["brief"], source_context=case["source_context"], style_hint=case["style_hint"]
        )
    )
    result = {
        "case_id": case["id"],
        "variant": variant,
        "model": model,
        "repeat": repeat,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "prompt": prompt,
        "calls": [],
        "safety_repairs": 0,
        "status": "error",
        "review": case["review"],
    }
    started = time.perf_counter()
    try:
        candidate = await generate(service, prompt, model, result["calls"])
        try:
            validate_html_canvas_document(candidate["html"])
        except HtmlValidationError as error:
            result["safety_repairs"] = 1
            candidate = await generate(
                service,
                _repair_prompt(original_prompt=prompt, invalid_html=candidate["html"], error=str(error)),
                model,
                result["calls"],
            )
            validate_html_canvas_document(candidate["html"])
        result.update(status="generated", content=candidate)
    except Exception as error:  # noqa: BLE001 - benchmark boundary records every provider failure in the denominator
        # Preserve failures in the denominator, without printing provider credentials.
        result["error"] = redact_text(str(error))
    result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return result


async def run(args: argparse.Namespace) -> int:
    if os.environ.get("ENVIRONMENT") != "local" or urlsplit(os.environ.get("DATABASE_URL", "")).hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise ValueError("Benchmark requires ENVIRONMENT=local and a loopback DATABASE_URL for an isolated database")
    cases = json.loads((HERE / "cases.json").read_text())
    ids = {case["id"] for case in cases}
    if unknown := set(args.case or []) - ids:
        raise ValueError(f"Unknown case IDs: {sorted(unknown)}")
    selected = [case for case in cases if not args.case or case["id"] in args.case]
    samples = [
        (case, variant, repeat)
        for case in selected
        for repeat in range(1, args.repeats + 1)
        for variant in args.variant
    ]
    random.Random(args.seed).shuffle(samples)
    args.output.mkdir(parents=True, exist_ok=False)
    service = LiteLLMService()
    semaphore = asyncio.Semaphore(args.concurrency)

    async def measured(sample: tuple) -> dict:
        case, variant, repeat = sample
        async with semaphore:
            result = await run_sample(service, case, variant, args.model, repeat)
            stem = f"{case['id']}-{variant}-{repeat}"
            (args.output / f"{stem}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
            if result["status"] == "generated":
                (args.output / f"{stem}.html").write_text(result["content"]["html"])
            print(f"{stem}: {result['status']} ({result['elapsed_seconds']}s)", flush=True)
            return result

    try:
        await start_funder_runtime()
        async with tenant_context(args.tenant):
            with service_principal_context(args.tenant):
                results = await asyncio.gather(*(measured(sample) for sample in samples))
    finally:
        await close_funder_runtime()
        if litellm.cache is not None:
            await litellm.cache.disconnect()
        await close_shared_http_client()
        await close_llm_counter_redis()
        await close_shared_redis()
        await close_database()
    summary = {}
    for variant in args.variant:
        rows = [row for row in results if row["variant"] == variant]
        elapsed = sorted(row["elapsed_seconds"] for row in rows)
        usages = [call["usage"] for row in rows for call in row["calls"]]
        summary[variant] = {
            "attempted": len(rows),
            "generated": sum(row["status"] == "generated" for row in rows),
            "safety_repairs": sum(row["safety_repairs"] for row in rows),
            "median_seconds": round(statistics.median(elapsed), 3),
            "p95_seconds": elapsed[math.ceil(len(elapsed) * 0.95) - 1],
            "total_tokens": sum(usage["total_tokens"] for usage in usages) if all(usages) else None,
            "visual_quality": "unreviewed",
        }
    (args.output / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return int(any(row["status"] == "error" for row in results))


def positive(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("Must be positive")
    return parsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory; never overwrites a previous run")
    parser.add_argument(
        "--tenant", required=True, help="Bootstrapped disposable local tenant; usage accounting stays enabled"
    )
    parser.add_argument("--model", default=_base_llm_config()["model"])
    parser.add_argument("--variant", nargs="+", choices=["baseline", "improved"], default=["baseline", "improved"])
    parser.add_argument("--case", action="append", help="Repeat to select case IDs; default is all 20")
    parser.add_argument("--repeats", type=positive, default=1)
    parser.add_argument("--concurrency", type=positive, default=2)
    parser.add_argument("--seed", type=int, default=42, help="Shuffles request order, not model randomness")
    raise SystemExit(asyncio.run(run(parser.parse_args())))
