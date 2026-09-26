# JSON pricing cutover: validation and consumer handoff

This release removes runtime shared-control-database **pricing** selection. It does
not complete shared-database retirement. Keep the control DSN and accounting
identity health gates until tenant-local identity and runtime independence ship.
The chat budget enforcement flag retains its existing default and semantics.

## Operation contracts

| Path | New attempt price authority | Required validation |
| --- | --- | --- |
| Direct chat, including Bedrock | Reviewed core JSON and registered extension ModelSpecs | Input/output, cache read/write, long-context and service-tier dimensions; reject missing dimensions before sending |
| OpenAI embeddings | `operations.json` | Exact input-token unit/rate; no LiteLLM or database fallback |
| Rerank and Titan embeddings | No reviewed operation price yet | Fail closed before sending; add reviewed rates and tests before use |
| LLM guardrails | Same chat attempt capture as other LLM calls | Independent paid attempt and usage accounting |
| xAI TTS | JSON character rate | Provider character count, frozen rate, correct character units |
| Chat audio | ModelSpec audio dimensions, where reviewed | Missing audio price rejects; text rates must not substitute |
| Batch/retries | Captured attempt schedule | Settle the saved schedule even after a catalog change or worker restart |
| OpenRouter and xAI chat | Exact provider receipt | Preserve request ceilings and receipt settlement; no catalog estimate substituted for an absent receipt |

Legacy `scope_bound` and `unconfigured` configuration markers resolve to standard
prices for future attempts without a tenant re-save. Historical configuration,
rate-card rows, and saved attempt evidence are not bulk rewritten. Configuration
API responses report `standard_list`; writes reject custom pricing choices.
The optional constant remains accepted for existing SDK callers.

Frozen schedules retain exact decimal prices and units. Their identity includes
the effective entry content as well as catalog version, so extension price changes
also produce a different identity. Replays use the saved schedule, not a new lookup.
Pricing-only model listing performs no credential or database I/O, regardless of
list size. Credential/access validation remains independent.

## Local evidence and limits

The implementation starts at merged core PR #1531, commit
`71998f036b552c12dd07f5306b82be5d54305756`. Tests use the locked environment with
`uv==0.11.7`, Python 3.11.15 and LiteLLM 1.84.10. The delivery report records the final
tested candidate commit. The broad unit/component command is:

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True uv run pytest tests/unit tests/component \
  -m 'not slow and not real_api and not live' --no-cov -q --timeout=40 \
  --ignore=tests/component/llm/test_anthropic_claude_thinking.py
```

The excluded Anthropic thinking file has 23 failures on the untouched base with
the same locked environment (92 tests in that file pass). These concern adaptive
thinking request expectations, not pricing. Keep this exclusion visible in CI
assessment rather than claiming the entire repository suite is green.
Database integration, paid provider calls, browser flows, hosted deployments and
consumer compositions have not been exercised for this change.

## Consumer composition prerequisites

Use an isolated QA composition with a recorded candidate core SHA, extension SHA,
frontend SHA, tenant, Redis, and database set. Do not switch an existing QA process,
port, tunnel or environment file without its owner's authorization. No deployment,
flag change or paid call is authorized by this document.

Local read-only checkout observations on 2026-09-22 (not remote-main attestations):

| Consumer | Extension checkout SHA | Existing core lock |
| --- | --- | --- |
| Xplor | `b5ea9b2631b730b32d60bd7efd1c97dab3fdfb1a` | `dffcfdc06321271fc942cc0b0b9f68de46aae508` |
| Syncly | `c4ee0c7636c7d9911945355dc2ec386c1cb2b7cc` | `eec60814840248cbe3d8a822c41124f2568143a7` |

Neither lock includes this candidate. Local harness source overrides can select
it for QA; distributed images require a merged core source tag and updated,
verified extension locks. Core source CI alone does not prove either consumer.

For Xplor, compose the candidate core with the Xplor extensions, admin and customer
chat, using the existing Bridge sandbox setup procedure. For Syncly, compose it
with Syncly extensions and `snc-spa`, using the Syncly stack procedure and Node 22.
Keep each consumer's approved tenant/service authentication configuration.

The SDK still advertises custom pricing and catalog refresh/rollback methods.
Remove those obsolete client choices in a focused companion; ordinary chat and
constant `standard_list` requests remain compatible. No UI release is needed solely
to change the core's price authority. Verify any externally maintained management
client before release because removed routes now return 404 and custom saves 422.

## QA sequence for each consumer

1. Record the exact composed SHAs, flag value and fixture scope. Keep the control
   database configured for identity. Start with the enforcement flag off.
2. Read model lists, including an existing legacy configuration. Check standard
   prices, cache/long-context fields and explicit unavailable models. Instrument
   pricing SQL to reject rate-card/catalog reads; allow identity SQL separately.
3. Exercise authorized chat, streaming, embeddings, guardrails, batch and audio/TTS
   paths with bounded fixtures. Check estimate versus actual, correct units,
   exactly-once accounting, and receipt requirements. Verify missing-price paths
   reject before any provider send.
4. Save an attempt before a catalog change, then settle/replay after changing the
   price and restarting the worker. Its old schedule must remain unchanged; a new
   attempt must receive the new schedule identity.
5. After separate approval to enable chat budget enforcement, cover under-budget,
   exhausted-budget, concurrent reservations, cancellation, provider failure,
   missing Redis and missing-price cases. Confirm no unintended provider sends
   and correct reservation release/settlement with both flag states.
6. Open Cost and Budget pages in both frontends. Check scope filters, estimated
   versus actual amounts, historical records, new chat spend and limit enforcement.
   Confirm background outbox/reconciliation workers catch up without duplicates.
7. Interrupt only the pricing lookup surface: normal priced operations must still
   work. A complete control-DB outage is expected to fail readiness/identity in
   this release; that is not evidence of full database independence.

## Ordered retirement follow-ups

The authoritative planning project is Syncly ES; Xplor mirrors are not the source
of scope. Related work: ES-256/258/260/262/263/264 and ES-275 through ES-281.

1. Complete reviewed operation price coverage and both-consumer QA for this
   standard-price policy. Reconcile the old custom-price migration backlog with
   the chosen removal policy. Maintain prices through reviewed JSON changes.
2. Move installation/provider scope and credential-version identity to tenant-local
   authority, preserving stable identity and replay ownership (ES-276).
3. Remove residual runtime control-DB callers, startup/readiness requirements,
   migration coupling and required secrets only after the identity change. Prove
   chat enforcement, Cost/Budget pages and worker recovery with the shared DB
   absent in both compositions (ES-277).
4. Complete predeploy and hosted verification, retention/export of historical
   evidence, and only then a separately authorized infrastructure teardown
   (ES-278 through ES-281). No physical DB deletion belongs in this pricing PR.

Core PR #1420 merged while this cutover was in review. Its extension provenance,
activation-date, exact Bedrock discovery and saved-snapshot contracts are retained;
its legacy DB pricing rollback mode is removed under the standard-price policy.
PR #1449's broader paid-exit/reporting work still requires separate reconciliation. Xplor #67
contains related Bedrock pricing/cache facts but was pinned to an older core
source; review and align its final pin before composition. This release does not
assert those companion PRs or either consumer are ready to deploy.
