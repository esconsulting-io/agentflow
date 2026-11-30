# Native decision models

Core exposes native OpenRouter decisions through its native HTTP adapter. The `evaluate_decisions` agent tool and
`POST /api/v1/llm/decisions` use the same durable service. No chat-completion fallback or inferred Boolean conversion
is performed. Initial text models are `openrouter/typesafe/jev-1.14` and `openrouter/perplexity/pplx-decider-v1.2`.

Enable a model using the normal tenant model policy and optionally set `default_decision_model` with
`PUT /api/v1/llm/config/decision-default`. Both start disabled. Platform credentials, BYO allowances, runtime model
restrictions and the trusted execution budget apply to every item. Decision models are excluded from chat defaults.
The catalog advertises `decision_question_types`.

OpenRouter's default model inventory excludes native decision models. Credential validation and model pickers
query `models?endpoints=/api/alpha/decisions` separately and cache its evidence independently from chat inventory.
Mixed chat/decision selections require at most two inventory probes per credential version.
The decision picker reports `provider_accessible` as true for a listed model, false after a confirmed
absence, and null when inventory could not be verified. Only a verified, policy-enabled model is available.
The configured workspace default remains visible through a probe outage.

## Submission and outputs

The agent tool calls a yes/no probability question `probability` and returns the numeric answer in
`probability`. The HTTP API and provider use `noul` for the same value, as in the HTTP request below.

```json
{
  "request_id": "c6f2b7cc-c43e-4486-92ab-82159b0dca81",
  "model": "openrouter/typesafe/jev-1.14",
  "blocking": false,
  "items": [{"id": "request-1", "state": "Find today's weather"}],
  "questions": {
    "research": {"type": "noul", "instructions": "Does this require external research?"}
  }
}
```

Submit 1–1000 unique item IDs and 1–64 named questions. `max_concurrent` is 1–20 (default 10); background workers
process bounded pages. `blocking=true` executes the same stored operation inline. `blocking=false` returns its queued
ID; retrieve it with `GET /api/v1/llm/decisions/{id}`. The agent tool uses the framework's normal `blocking=false`
background-tool mechanism around this same operation.

`GET /api/v1/llm/decisions/requests/{request_id}` recovers the operation by its original submission UUID after a
lost HTTP response. The response's `progress` includes status counts and an ordered `{id, status}` entry for every
item, including pending and processing work. Finished answers remain in `results`. Item results commit individually;
the batch's coarse processed counter is refreshed once per page rather than scanning the batch after every item.

An optional `callback: {url, secret}` on submission or retry requests sends a signed terminal notification through
the existing completion-callback outbox. Use an HTTPS public destination and a secret of at least 32 characters.
The body contains `operation: "decision"`, `run_id` (operation UUID), `message_id` (submission UUID), and
`run_status` (`completed`, `failed`, or `cancelled`); no conversation identity is fabricated. Its signing secret
is encrypted in durable job metadata, and notification enqueue commits in the same transaction as the terminal
transition. Delivery may repeat, so receivers must persist receipts idempotently and retrieve the operation before
routing. A completed batch may contain failed items. Callback transport failure does not invalidate paid results.

- `noul`: numeric probability of yes, 0–1.
- `choice`: selected declared criterion ID and its distribution; criteria are a map of IDs to descriptions.
- `score`: numeric rubric score, distribution and echoed `legend`; criteria are 2–10 descriptions in score order.
- Refusals, malformed responses, failures, cancellation and uncertain submissions remain explicit non-successes.

The response retains the frozen question definitions, admitted model, per-item served model, provider request ID,
usage and exact `cost_usd` decimal string. A score is not confidence; a prediction is not observed ground truth or
authorization for a subsequent action. Route only on successful answers using application-selected thresholds.

Reuse the same UUID with identical input after a lost response. Changing input or funding under that UUID returns
409. Retrieval and cancellation require the operation's owner, tenant and runtime scope. UUID reuse by another owner
does not reveal their operation.

`POST /{id}/cancel` stops an existing operation. `POST /requests/{request_id}/cancel` also retains Stop before a delayed
submission arrives. Completed results remain readable. Already dispatched requests still settle their actual charge.
On worker recovery, completed items survive, pending items may run, and previously processing items become
`submission_unknown`; they are never automatically dispatched twice. `POST /{id}/retry` accepts only selected failed
items explicitly marked `retryable`, under a new submission UUID. Charged, refused or uncertain items cannot be resent.

## Accounting and delivery

Every paid dispatch requires normal rate and monetary admission. The conservative hold reserves the catalog input
window per question because the proprietary tokenizer is not certified locally. The reviewed models charge only
input tokens; an unsupported billable dimension fails admission. Exact provider `usage.cost` is captured from raw
response bytes before SDK float conversion, including paid malformed answers. Settlement uses the existing durable
provider-attempt and usage-outbox machinery, including user/funder/run budgets. Versioned served IDs are retained
separately from the admitted billing model. Unknown receipts retain financial uncertainty and are not free retries.

Migration `0383_decision_models` adds the nullable default only; existing workflows and defaults are unchanged.
Consumer adoption requires a published immutable shared alpha. Follow `AGENTS.md`: Core PRs target `alpha/shared`;
Core merge and publication do not deploy a consumer. Stop new decision submissions before rollback; retain all
operation/results and financial evidence. Do not downgrade tenant databases as part of image rollback.

## Verification

`tests/integration/test_decision_operations.py` crosses HTTP, real PostgreSQL/Redis admission and settlement, native
SDK transformation, batch-worker recovery, replay/Stop and both agent tool execution modes. Only provider transport
and installation credentials/policy are substituted. It verifies one charge per item and retained versioned model IDs.
Unit tests cover native shapes, invalid routing evidence, exact raw charges, policy refusal and admission bounds.
Existing OpenRouter chat and Bedrock exact-usage tests qualify the pinned LiteLLM upgrade.
Responses EOF regression tests verify that the pinned SDK's early-EOF exception retains Core's retry-before-output
and no-retry-after-output behavior; unrelated transport errors continue to propagate.

The opt-in `tests/integration/test_decision_live.py` uses `DECISION_QUALIFICATION_OPENROUTER_KEY`, disposable funded
fixtures and synthetic text. It sends one three-question request to each model and verifies actual exact settlement;
it does not test model calibration. CI excludes this `real_api` test. Never commit credentials or use a real tenant DB.
