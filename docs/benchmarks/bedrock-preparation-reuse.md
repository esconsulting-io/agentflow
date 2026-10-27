# Bedrock preparation reuse

The reported deployed hello opened six STS identity requests and two inference-profile inventory requests.
The existing inference credential cache does not cover every model-access resolver. Different exact model targets
also have different discovery cache keys, even though they fetch the same inference-profile inventory.

This change reuses the platform SDK session and STS identity for 30 seconds, checks refreshed frozen credentials on
every use, and shares the profile inventory between exact profile targets. Only the requested models become public
access evidence. Discovery retains its existing billing/credential owner, region and full-secret separation;
published access evidence remains specific to the tenant, credential version and mode.
Evidence retains its original observation time and five-minute expiry. Explicit refresh bypasses both cache levels.

## Controlled before/after measurement

Baseline: `9f48e88db8dd3865e3435ec299d119048d78710f`. Candidate: this PR.
Python 3.11.17, boto3 1.43.72, macOS ARM64. Ten iterations per revision, six concurrent payer resolutions followed by
two concurrent, distinct Sonnet/Haiku profile targets. The SDK module default session is initialized before measurement;
application identity/discovery caches start cold each iteration. The warm sample repeats the same workload immediately.

The harness uses real boto3 sessions and clients, replaces the AWS transport with fixture responses, and injects
50 ms per remote operation. These are measured component timings under a controlled delay, **not live AWS or chat
TTFT measurements**. The local Xplor AWS SSO session was expired; no live before/after claim is made.

| Per workload | Cold baseline | Cold candidate | Warm baseline | Warm candidate |
|---|---:|---:|---:|---:|
| New SDK sessions | 6 | 1 | 6 | 0 |
| STS GetCallerIdentity | 6 | 1 | 6 | 0 |
| ListInferenceProfiles (one-page fixture) | 2 | 1 | 0 | 0 |
| Median identity stage, ms | 494.193 | 91.146 | 488.370 | 0.563 |
| Median discovery stage, ms | 57.709 | 56.631 | 0.102 | 0.073 |
| Median combined stages, ms | 553.729 | 148.667 | 488.469 | 0.639 |

Counts matched in every iteration. Stage medians need not sum to the median total. Remote requests overlap;
request counts cannot be converted into additive deployed seconds saved. Multi-page inventories retain pagination.
Foundation-model availability checks and API-key discovery keep their existing paths.

Run the same candidate harness from outside either source tree with the locked candidate environment:

```sh
AGENTFLOW_ALLOW_NO_DATABASE=true DD_TRACE_ENABLED=false MODEL_CATALOG_AUTO_REFRESH=false \
LITELLM_LOCAL_MODEL_COST_MAP=true PYTHONPATH=/absolute/path/to/revision \
/absolute/path/to/locked-venv/bin/python /absolute/path/to/candidate/scripts/benchmark_bedrock_preparation.py \
  --iterations 10 --delay-ms 50
```

Tests cover concurrent callers, refreshed token/secret/access key, region/environment changes, nonrenewing expiry
(including expiry crossed during a slow SDK refresh),
retry after STS or discovery failure, incomplete identity rejection, independent returned dictionaries, exact-target
filtering, explicit refresh, tenant/version/mode isolation and cancelled waiters. The older mocked exact-target test
is consolidated into the transport-boundary inventory test. Relevant negative mutations are checked locally.

This does not change database checkout scheduling or reduce the runtime tool/prompt payload. Hosted end-to-end
latency remains unverified; no deployment is part of this PR.
