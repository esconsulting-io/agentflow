"""Offline SDK benchmark: six payer resolutions and two distinct profile targets.

Run this same file with PYTHONPATH pointing at either revision. Only the AWS
transport and supported fixture model IDs are replaced. No credentials or AWS
access are needed. Injected RTT is illustrative, never a hosted TTFT prediction.
"""

import argparse
import asyncio
from collections import Counter
import json
import os
from statistics import median
from threading import Lock
import time
from unittest.mock import patch

import boto3
from botocore.client import BaseClient

from framework.services import bedrock_llm
from framework.services.tenant_llm_service import _platform_bedrock_default_chain_components

MODELS = ("bedrock/us.anthropic.claude-sonnet-4-6", "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0")


async def benchmark(iterations: int, delay_ms: float) -> dict:
    counts, lock = Counter(), Lock()
    session_factory = boto3.Session

    def session(**kwargs):
        with lock:
            counts["sdk_sessions"] += 1
        return session_factory(**kwargs)

    def remote(_client, operation, _params):
        with lock:
            counts[operation] += 1
        time.sleep(delay_ms / 1000)
        if operation == "GetCallerIdentity":
            return {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:role/fixture", "UserId": "fixture"}
        if operation == "ListInferenceProfiles":
            return {
                "inferenceProfileSummaries": [
                    {"inferenceProfileId": model.removeprefix("bedrock/"), "status": "ACTIVE"} for model in MODELS
                ]
            }
        raise AssertionError(f"Unexpected AWS operation: {operation}")

    results = {phase: [] for phase in ("cold", "warm")}
    with (
        patch.dict(
            os.environ,
            {
                "AWS_ACCESS_KEY_ID": "fixture",
                "AWS_SECRET_ACCESS_KEY": "fixture",
                "AWS_SESSION_TOKEN": "fixture",
                "AWS_EC2_METADATA_DISABLED": "true",
            },
        ),
        patch.object(boto3, "Session", side_effect=session),
        patch.object(BaseClient, "_make_api_call", remote),
        patch.object(bedrock_llm, "_is_supported_bedrock_model", lambda model: model in MODELS),
    ):
        # Warm the SDK's module default independently of our application caches.
        boto3.setup_default_session()
        for _ in range(iterations):
            try:
                from framework.services import bedrock_identity
            except ImportError:  # Baseline predates the reusable identity provider.
                pass
            else:
                bedrock_identity._sessions.clear()
                bedrock_identity._identities.clear()
            discovery = bedrock_llm.BedrockModelDiscovery()
            credentials = bedrock_llm.BedrockCredentialPayload(auth_mode="aws_credentials", aws_region="us-west-2")
            for phase in results:
                counts.clear()
                start = time.perf_counter()
                await asyncio.gather(
                    *[asyncio.to_thread(_platform_bedrock_default_chain_components, "us-west-2") for _ in range(6)]
                )
                identity_done = time.perf_counter()
                evidence = await asyncio.gather(
                    *[
                        discovery.discover_evidence("fixture:v1:platform", credentials, target_model_ids=[model])
                        for model in MODELS
                    ]
                )
                end = time.perf_counter()
                assert [tuple(model.id for model in item.models) for item in evidence] == [(MODELS[0],), (MODELS[1],)]
                results[phase].append(
                    {
                        "identity_ms": (identity_done - start) * 1000,
                        "profiles_ms": (end - identity_done) * 1000,
                        "total_ms": (end - start) * 1000,
                        "calls": dict(counts),
                    }
                )
    return {
        "iterations": iterations,
        "injected_rtt_ms": delay_ms,
        "results": {
            phase: {
                "median_ms": {
                    key: round(median(row[key] for row in rows), 3)
                    for key in ("identity_ms", "profiles_ms", "total_ms")
                },
                "call_counts_each_iteration": [row["calls"] for row in rows],
            }
            for phase, rows in results.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--delay-ms", type=float, default=50)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(benchmark(args.iterations, args.delay_ms)), indent=2))
