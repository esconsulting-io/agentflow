# Persistence outbox recovery

Handlers declare a finite committed-failure budget through `OutboxRetryPolicy`.
The default is eight attempts with operator retry disabled. Transcript, execution
completion, snapshot, cleanup and callback handlers use twelve; follow-up/wake
handlers use eight. These handlers permit operator retry after exhaustion.
Financial receipt and provider-attempt handlers use sixty-four and prohibit
this generic operator override.

Ordinary failures back off exponentially, capped at one hour. Exhaustion and
`TerminalOutboxError` retain the original row at `next_retry_at = infinity` rather
than deleting its payload, issuer or payment evidence. Parking emits the
`outbox.dead_letter` metric and a structured diagnostic; queue-depth inspection
also reports terminal rows. Deployment monitoring must alert on these signals;
this change does not create a hosted alert. The attempt counter records committed
failures. A crash or uncertain commit can replay an attempt without incrementing
it: delivery remains at least once and handlers still need idempotent effects.

## Inspect and retry

The mounted internal endpoints require a tenant-bound **service** principal with
`agentflow:outbox:operate` (or the existing matching wildcard permission). Human
admin permission alone does not grant this operation.

- `GET /internal/outbox/parked?limit=50&after=<uuid>` returns content-free metadata,
  including handler, lifetime attempts, exhaustion/permanent reason and retry
  eligibility. The maximum page size is 100; use `next_cursor` for keyset paging.
  It never returns payloads, credentials or raw error messages.
- `POST /internal/outbox/<id>/retry` accepts only
  `{"expected_attempts": 12, "reason": "dependency repaired"}`. Use the attempt
  value from inspection. A changed or ineligible entry returns 409; a missing
  entry returns 404. Boolean/string attempt numbers and extra fields are refused.

A grant locks the row, verifies its current state and records a redacted audit
reason in the same transaction. It schedules **one** worker attempt, preserving
lifetime attempts, payload and issuer. Failure parks it again even if a newer
worker's automatic budget increased. Success deletes the original intent after
its normal handler transaction. Duplicate grants conflict. This endpoint never
runs a handler inline, replaces credentials, or bypasses its write-authority
fences. Diagnose the underlying dependency before granting another attempt.

Permanent errors, malformed/plaintext callback quarantine, stale authority and
financial intents cannot be reopened through this API. Callback handlers retain
their existing acknowledgement behavior for an explicitly rejected remote
destination/response: they emit rejection metrics and return without another
HTTP attempt. Such acknowledged entries are removed, rather than dead letters.
Use the corresponding
domain recovery procedure after reviewing its retained evidence. In particular,
parking a financial intent does not mark an unknown provider outcome as no-spend,
settle a charge, remove a hold or authorize a new paid request.

## Migration and compatibility

`0398_outbox_parked_index` follows `0397_catalog_origin_receipts`. It adds only a
concurrent partial index on parked row IDs for bounded inspection, without
rewriting existing intents. Downgrade removes only this index. Existing parked
rows remain retained; old exhausted/permanent rows without the new exhaustion
marker are inspectable but are not silently made retryable.

Old workers do not enforce these budgets or the single operator-attempt marker.
Qualify all API and worker processes before relying on fleet-wide bounded retry
or enabling the operator scope. During a rollback, revoke that scope and retain
parked rows; do not reset counters or rewrite their payloads. No fleet activation
or credential changes are performed by this implementation.

## Regression evidence

`tests/integration/test_outbox_retry_operations.py` owns the PostgreSQL/API proof:

- `test_capped_handler_parks_then_one_audited_operator_attempt_preserves_original_intent`
  exercises backoff, exhaustion, rollback of failed SQL effects, stale/duplicate
  grants, a policy increase, one-attempt re-parking, audited replay and one final
  committed effect.
- `test_operator_rejects_humans_missing_scope_invalid_body_and_permanent_quarantine`
  protects service authority, strict requests, content-free keyset pages and
  refusal to replay retained plaintext callback evidence.
- `test_financial_receipt_exhaustion_retains_evidence_without_generic_operator_override`
  protects the leased financial cap, unchanged intent/provider evidence and
  refusal of generic replay. It does not certify a live provider outcome.

A test-only in-memory mutation removing the cap fails the first scenario at the
second failure's required parked state. Existing terminal-failure and leased
slow-reconciliation tests retain their respective fence/isolation coverage.
