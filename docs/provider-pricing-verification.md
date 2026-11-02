# Provider pricing verification

## Cross-repository model contract

The scheduled `Provider Catalog Contract` workflow generates schema 3 of
`model-availability-contract.json` only from a clean AgentFlow checkout. The
artifact records both the producer commit and a SHA-256 identity of every
tracked or non-ignored source file, in addition to the API manifest hashes.

Before merging a corresponding SPA change, run its
`test:merge-readiness:model-contract` script with the downloaded artifact and
the producer identities shown in the AgentFlow workflow summary:

```bash
AGENTFLOW_MODEL_AVAILABILITY_CONTRACT_PATH=/path/to/model-availability-contract.json \
EXPECTED_AGENTFLOW_HEAD_SHA=<producer-commit> \
EXPECTED_AGENTFLOW_SOURCE_SHA256=<producer-source-sha256> \
npm run test:merge-readiness:model-contract
```

The SPA gate rejects a missing artifact, a different commit or source tree, a
dirty producer, malformed exact decimal prices, or any model/provider partition
that differs from the authenticated AgentFlow APIs. A locally generated dirty
artifact may support debugging, but it is never merge-readiness evidence.

Every catalog refresh also fetches the current first-party OpenAI model pages,
Anthropic pricing table, Google pricing table, and AWS Bedrock offer data. The
reviewed direct-provider rates must exactly match those sources. A mismatch
retains the last committed catalog for diagnosis but immediately marks it
stale, makes readiness fail, and blocks direct non-receipt dispatch until the
reviewed rate card is updated. OpenRouter and xAI chat remain
receipt-authoritative; their exact response charge is persisted instead of a
calculated estimate.

## Paid receipt canary

The `Provider Catalog Contract` workflow has a manual
`run_paid_receipt_canary` input. It makes one one-token OpenRouter request and
one one-token xAI request only when explicitly enabled. The test derives the
expected charge from each provider's live model-price API and native token
counts, then requires exact equality with OpenRouter `usage.cost` or xAI
`usage.cost_in_usd_ticks`.

The live provider boundary and persistence boundary are intentionally separate
tests. For complete source-to-database proof, run the paid canary together with
the disposable-PostgreSQL exact persistence suite:

```bash
RUN_PAID_PROVIDER_RECEIPT_CANARY=true \
OPENROUTER_API_KEY=... XAI_API_KEY=... \
uv run pytest tests/system/test_live_provider_receipt_canary.py --no-cov -vv

DATABASE_URL=postgresql+asyncpg://... \
REDIS_URL=redis://localhost:6379/14 \
uv run pytest tests/integration/test_provider_cost_persistence.py --no-cov -vv
```

The paid canary is not scheduled and is not run on pull requests, so routine CI
cannot silently create provider spend.

`scripts/verify_provider_pricing.py` is an opt-in, offline canary for one provider request. It compares three independent
facts without importing AgentFlow runtime services, resolving credentials, sending prompts, or making network calls:

1. the expected total calculated from a reviewed rate source and provider-native token usage;
2. the provider's actual charge, supplied by an exact response receipt or a request-correlated raw provider record;
3. the total persisted by AgentFlow, when supplied separately.

AgentFlow persistence is never accepted as provider truth. OpenRouter `usage.cost` and xAI
`usage.cost_in_usd_ticks` are exact response receipts. A matching calculated or persisted total alone fails closed.
Caller-authored summaries are never provider truth, even if they label themselves as an export or statement.

## Replay a capture

From the repository root:

```bash
uv run python scripts/verify_provider_pricing.py \
  --capture /path/to/openrouter-capture.json \
  --rate-source /path/to/model-catalog-snapshot.json \
  --billing-evidence /path/to/raw-openrouter-generation-response.json \
  --persisted-total-usd 0.00182 \
  --output /tmp/provider-pricing-report.json
```

`--billing-evidence` accepts only a raw response supported by a provider-native importer. It is optional when the
request response itself has an exact OpenRouter or xAI receipt.
`--persisted-total-usd` is always optional and only compares AgentFlow persistence with the known provider charge. The default rate-card comparison
tolerance is `0.000000000001` USD and can be changed with `--tolerance-usd`. Exact provider receipts, independent
billing records, and AgentFlow persistence must equal each other exactly; the tolerance never accepts two different
provider-charge values. It applies only to the independently calculated rate-card comparison.

Exit codes are:

- `0`: the provider charge is verified, the rate card matches, and any supplied persisted total matches.
- `1`: valid inputs lack provider truth or contain a cost mismatch.
- `2`: a capture, route, usage, rate source, raw billing record, amount, or output path is invalid.

The `provider-pricing-verification/v2` report separates `expected_rate_card_total_usd`,
`provider_reported_total_usd`, `billing_evidence`, `provider_truth_total_usd`, and `persisted_total_usd`. It also emits
`provider_charge_verified`, `rate_card_reconciled`, `persistence_reconciled`, exact Decimal deltas, correlation IDs,
failed checks, and `pass`. A stale rate card makes `rate_card_reconciled` and the overall report fail; it does not turn
an authoritative provider charge into an unverified charge. Likewise, a persistence mismatch does not invalidate the
provider charge. The report never copies request messages, request headers, response content, credentials, raw response
payloads, or raw billing
records. For imported evidence it retains only the importer name, exact derived total, provider record IDs, and SHA-256
of the exact source bytes.

## Provider capture contract

The harness intentionally has no live mode. Live capture is a separate, explicitly reviewed operator action:

1. Invoke exactly one provider directly with its official SDK or a reviewed `curl` command. Use the command's normal
   secret mechanism; never copy a key into shell history, the capture, or this harness.
2. Use the direct route below. Redirects and proxies are not allowed. A direct OpenAI, Anthropic, xAI, Bedrock, or
   Google capture must never use OpenRouter.
3. Use a minimal non-sensitive prompt. Save only provider usage, identifiers, and allowlisted correlation headers.
   Remove prompts, request headers, response prose, tool arguments, and keys before retaining the capture.
4. Package the sanitized result as `provider-pricing-capture/v1`. `route.provider` must equal `provider`, `route.url`
   must be a credential-free HTTPS URL without a query or fragment, and `model` must retain its provider-qualified
   AgentFlow identity.
5. Replay the capture. A successful request or a matching calculated total is not proof of the provider's charge.

| Provider | AgentFlow model prefix | Direct host |
|---|---|---|
| OpenAI | `openai/` | `api.openai.com` |
| Anthropic | `anthropic/` | `api.anthropic.com` |
| xAI | `xai/` | `api.x.ai` |
| Bedrock | `bedrock/` | `bedrock-runtime.<region>.amazonaws.com` |
| Google | `gemini/` or `google/` | `generativelanguage.googleapis.com` or `*.aiplatform.googleapis.com` |
| OpenRouter | `openrouter/` | `openrouter.ai` |

After the reviewed live command writes a sanitized response to `$PROVIDER_RESPONSE_JSON`, package it without reading a
credential or prompt:

```bash
jq -n \
  --arg captured_at "$CAPTURED_AT" \
  --arg provider "$PROVIDER" \
  --arg model "$AGENTFLOW_MODEL" \
  --arg route_url "$DIRECT_PROVIDER_URL" \
  --slurpfile response "$PROVIDER_RESPONSE_JSON" \
  '{
    schema_version: "provider-pricing-capture/v1",
    captured_at: $captured_at,
    provider: $provider,
    model: $model,
    route: {provider: $provider, url: $route_url},
    response_headers: {},
    response: $response[0]
  }' > "$SANITIZED_CAPTURE_JSON"
```

Only these response-header names are copied into report correlation IDs: `cf-ray`, `openai-request-id`, `request-id`,
`x-amzn-requestid`, `x-generation-id`, `x-goog-request-id`, and `x-request-id`.

Provider usage is read from native fields:

- OpenAI, OpenRouter, and xAI: prompt/input, completion/output, cache read/write, and reasoning details. Reasoning is a
  subset of output and is not double-counted.
- Anthropic: input, output, cache read, and cache creation tokens.
- Bedrock: input, output, cache read, and cache write tokens.
- Google: prompt, cached content, candidates, tool-use prompt, and thought tokens. Thought tokens are billable output.

The harness validates conflicting aliases and provider totals when present. It supports explicit service-tier tables,
long-context thresholds, five-minute and one-hour cache writes, and exact Decimal arithmetic. Anthropic and Bedrock
one-hour cache writes use the documented two-times-input rate. See the official
[Anthropic pricing](https://docs.anthropic.com/en/docs/about-claude/pricing),
[Amazon Bedrock caching](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html), and
[Gemini token accounting](https://ai.google.dev/gemini-api/docs/generate-content/tokens) contracts.

## Provider-native billing evidence

`--billing-evidence` never accepts a normalized summary or a caller-supplied total. The verifier dispatches the exact
file bytes to a provider-specific importer, validates native identifiers against the request capture, and derives the
charge from native amount fields. Unsupported providers and unsupported record shapes fail closed.

The current importer accepts the raw JSON response from OpenRouter's
[`GET /api/v1/generation`](https://openrouter.ai/docs/api/api-reference/generations/get-generation) endpoint. Fetch it
with the generation ID from the original response, save the body exactly as returned, and pass that file directly:

```bash
curl -fsS -G https://openrouter.ai/api/v1/generation \
  -H "Authorization: Bearer $OPENROUTER_API_KEY" \
  --data-urlencode "id=$GENERATION_ID" \
  > "$RAW_OPENROUTER_GENERATION_JSON"
```

The raw response must have this provider-owned shape; additional fields inside `data` are allowed because OpenRouter
may add metadata:

```json
{
  "data": {
    "id": "gen-123",
    "model": "anthropic/claude-sonnet-4",
    "request_id": "req-123",
    "total_cost": 0.00182,
    "usage": 0.00182
  }
}
```

The importer requires `data.id` to match the captured generation ID, `data.model` to match the captured model, and
`data.request_id` to match when both artifacts provide one. It derives the charge from numeric `data.total_cost` and
requires numeric `data.usage` to agree when present. Decimal strings, normalized `total_usd` summaries, caller-selected
`source.type` labels, extra top-level fields, mismatched IDs/models, and conflicting charge fields are rejected.

[OpenAI organization costs](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage),
[Anthropic cost reports](https://platform.claude.com/docs/en/api/admin/cost_report/retrieve),
[Amazon CUR](https://docs.aws.amazon.com/bedrock/latest/userguide/cost-mgmt-understanding-cur-data.html), and
[Google Cloud Billing exports](https://cloud.google.com/billing/docs/how-to/export-data-bigquery-tables/standard-usage)
are aggregate billing sources: their documented records do not carry the original inference request ID. They are useful
for aggregate spend review, but this per-request verifier does not pretend they can certify one request's
charge. Until a direct provider exposes a request-correlated native charge record, its response can verify token usage
and its rate card can be checked, but `provider_charge_verified` remains false. This deliberate limitation prevents a
hand-authored summary or an ambiguous time bucket from being promoted to actual per-request cost.

## Rate sources

The preferred rate source is a captured AgentFlow model-catalog snapshot. The harness reads `snapshot.facts[model]`,
or `snapshot.discovered[model]`, and reports its snapshot ID, fetch time, and model provenance. It supports base,
long-context, and explicit service-tier rate tables.

Catalog provenance is provider-specific. OpenRouter rates and live xAI rate
updates come from their first-party model APIs; xAI keeps its reviewed code
rate card when the authenticated catalog is unavailable. Bedrock rates come
from AWS Price List data and retain source region, routing mode, service tier,
meter, and cache TTL dimensions. Direct OpenAI, Anthropic, and Google rates are
reviewed code-owned copies that are re-verified against first-party pages on
every refresh; LiteLLM may enrich routing and capability metadata but cannot
replace provider prices. Static rate-card identity is content-derived and does
not change merely because model inventory refreshed.
Discovered models with incomplete pricing remain visible with a null rate
table, but are not invocable until the resolved credential billing scope has
an authoritative rate card covering the operation.

For a provider rate card not yet in the catalog, use this strict shape:

```json
{
  "schema_version": "provider-pricing-rate-card/v1",
  "rate_source": {
    "id": "provider-rate-card-2026-08-21",
    "source": "reviewed provider pricing page captured 2026-08-21",
    "captured_at": "2026-08-21T12:00:00Z"
  },
  "models": {
    "openai/gpt-5.5": {
      "provider": "openai",
      "cost_per_1k_tokens": {
        "input": "0.005",
        "output": "0.03",
        "cached": "0.0005",
        "cache_write": "0.005"
      }
    }
  }
}
```

All four rate buckets are required, including zero-valued buckets. Unknown service tiers, missing long-context tables,
malformed or negative counts, conflicting native fields, impossible cache/reasoning counts, and binary-float amounts
fail before a report can pass. The independent calculation never calls LiteLLM's cost calculator.

## Runtime accounting boundary

Every interactive, embedding, rerank, model-probe, and provider-batch call captures the resolved provider credential
identity and effective immutable rate card before the network call. Any terminal call with authoritative billable
evidence persists one exact execution charge, regardless of whether the execution itself succeeded or failed. The
charge uses native usage or a provider receipt plus the captured billing identities. The write is idempotent and a
retry with different charge facts is a hard conflict.

Future requests use the reviewed code-owned catalog regardless of legacy pricing
markers. Custom rate selection and pricing DB lookup are retired. Only the optional
constant `standard_list` remains in the configuration API. Existing configuration and
billing-scope markers do not strand execution or change historical charges. OpenRouter
and xAI chat still require exact provider cost receipts. xAI TTS captures the JSON
character schedule. Missing reviewed rates fail closed without a LiteLLM fallback.

`POST /llm/config/test-key` validates candidate credentials through provider-owned,
non-billable APIs. It does not run inference, reserve budget, or write an execution charge.

Provider-returned model IDs are resolved only inside the captured card's provider
and operation partition. An exact ID, a registered alias, or a unique bare ID is
recorded as the card's canonical provider-qualified ID. Unknown and ambiguous
variants fail closed rather than borrowing the requested model's price.

There is deliberately no pending, estimated, or manually settled cost state. Missing or stale rate cards, missing
exact receipts, ambiguous price dimensions, and conflicting idempotency facts fail closed before dispatch whenever
possible. A process loss after provider dispatch but before terminal evidence leaves a durable `dispatchable` attempt
parked with its admission hold and an operator-visible error. This phase does not invent a number, erase the evidence,
or expose a reconciliation API for that unknowable request-level charge.

One spend contract covers every dispatched request. A charge is either known or `unknown`:

- **Known.** The provider's exact receipt or the captured rate card priced the request, and the ledger settles that
  amount. A known `$0.00` means nothing was dispatched, or the provider priced the call at zero with a receipt.
- **Unknown.** The request was dispatched but its exact charge cannot be established: a missing or malformed receipt,
  omitted billable usage, a price available only as an estimated ceiling, a broken stream, or an accounting error.
  No estimate is settled into the ledger. The dispatch attempt becomes `unknown` and keeps its budget hold. Chat
  errors are classified `charge_unknown`, never `model_policy`. Evaluation attempts are `unknown` and their cost is
  `incomplete`. No report, API field or UI may render an unknown charge as `$0.00` or as available.

BYO-key tenant calls count against the user and funder budget caps exactly like platform-key calls.

Customer spend APIs, budget rollups, seeded balances, enforcement counters,
conversation totals, and traces include only schema-v1 exact execution charges.
Legacy usage rows remain available for operational request counts but their
historical estimated dollar fields are never presented or enforced as spend.

Provider Batch API submission is one admitted paid exit. Before anything reaches the provider, the whole job is
admitted as a single dispatch attempt (`operation=provider_batch`, priced as `chat_completion` at the `batch` service
tier) under the funding context verified when the job was created and its owner. The attempt freezes the captured
rate card as its price snapshot and holds the sum of every item's chat estimate (counted input tokens at the item's
own input tier plus the batch's single output limit); funder admission re-derives that sum from the recorded
`item_input_tokens` and `output_tokens`. The request is sent with the exact credential the attempt captured, never a
re-resolved key. Validation resolves the same tenant credential (no environment-key fallback), and every later poll,
cancel and recovery verification uses only the credential version recorded in the submission checkpoint; a rotated or
revoked credential raises `ProviderBatchCredentialUnavailableError` instead of reaching the provider with another key
(polling keeps the job and releases its lease; recovery attach returns 409). An authoritative provider rejection, a
lost claim, or a failure before the send closes the attempt as no-spend and releases its hold; an ambiguous send keeps
the hold until the batch is recovered and settled. Because the provider can still bill a batch until its completion
window closes, an unknown provider-batch hold expires only after `PROVIDER_BATCH_COMPLETION_WINDOW_HOURS` (24, the
window AgentFlow requests) plus `AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS` (default 48), not after the generic
`AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS`.

The submission also has a separate crash boundary. A durable checkpoint containing provider, resolved model,
item count, request digest, AgentFlow correlation ID, the immutable execution charge plan and the admitted attempt
reference is committed in one transaction before provider creation. A crash afterward moves
the job to `submission_unknown`; that state cannot be cancelled, retried, reset, or deleted. Tenant admins use:

- `GET /admin/provider-batch-recoveries`
- `POST /admin/provider-batch-recoveries/{job_id}/attach`

Attachment retrieves the external batch with the tenant credential, verifies its provider correlation and item count,
then resumes normal polling. The same provider batch ID cannot be attached to two AgentFlow jobs. The poller durably
settles the admitted attempt (its usage event key is `provider_batch_usage_{job_id}:{claim token}`) before completing
the job, and every billed line must be one of the attempt's snapshot rates, so retries cannot duplicate or reprice
cost.
If local accounting fails after the provider is terminal, the polling lease is released for retry and the job is not
misclassified as a provider failure. Exact provider receipts on failed or cancelled batches are persisted before the
terminal job state.
