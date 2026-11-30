# Durable run-completion callbacks

A non-streaming chat with `callback_url` and `callback_secret` returns 202 only
after its run exists and its encrypted destination commits in PostgreSQL.
Registration precedes agent execution. Run admission and destination registration
are separate commits: a process that stops between them has not acknowledged a
callback. Registration failure remains a 503, without a process-local or Redis
write fallback.

Migration `0395_durable_run_callbacks` stores one immutable destination in
`conversation_run_callbacks`, outside run metadata and public run serializers.
The signing secret is encrypted with the run ID as authenticated associated data.
The same destination/secret can be registered again; conflicting registration is
refused. A terminal run without an existing destination cannot accept a new one.

The terminal-status trigger inserts `deliver_run_callback` into the existing
persistence outbox in the same transaction as the run's completed/failed/cancelled
CAS. It records that outbox UUID on the destination. Outbox insertion failure
rolls back terminalization. This also covers targeted takeover recovery and the
bulk orphan sweep, which need no post-commit callback loop or per-run query.

Post-commit notification only starts an optional fast apply. A crash, failed wake,
Redis loss or different delivery worker cannot erase the committed intent. The
outbox owns transient retry/backoff. Deleting an applied outbox row leaves its
stable identity on the destination, so another finalizer cannot create a second
intent. HTTP delivery remains at least once: a lost response can cause a repeated
POST. Receivers must deduplicate by `run_id`; retries carry the same identifiers,
terminal status and HMAC-signed canonical bytes, without conversation content.
Existing public-network/redirect checks and permanent rejection behavior remain.

## Migration and rollback

Apply 0395 before deploying the new registration code. Every API and delivery
worker needs the same `ENCRYPTION_KEY` and the normal outbox polling loop. Keep
the key available until pending registrations/deliveries drain; restart must not
rotate it. The SQL destination follows its run's deletion lifecycle, while its
queued outbox intent retains the evidence needed for delivery.

A read-only bridge consumes encrypted registrations previously accepted into Redis. No new
code writes them or extends their original hard-ceiling TTL. They retain the
pre-upgrade crash/outage gap and cannot be reconstructed if Redis already lost
them. Inventory/drain older API writers before claiming all accepted callbacks
use the durable protocol. The bridge is removable only after those writers and
their pending registrations drain.

Retain the table and terminal trigger on application rollback: older terminal
workers still produce durable deliveries for already-registered PostgreSQL
callbacks, and their existing outbox handler can send them. Older admission
workers start using the old Redis-only protocol again. Do not downgrade away
pending destinations or outbox intents; the migration explicitly refuses that
lossy operation. Hosted rollout, fleet inventory and external recipient behavior
are separate from local PostgreSQL/Redis/HTTPS proof.

The focused regression journey exercises the actual admission helper, literal
Redis process restart, post-commit notification failure, a real owned HTTPS
receiver returning 503 then 204, matching HMAC/body on retry, and one durable
outbox identity after completion. A second scenario injects callback insertion
failure to prove terminal rollback, then uses the real bulk orphan sweep twice
to prove one failed callback without a post-commit notifier.

## Plaintext protocol retirement

Delivery refuses any stored payload containing `callback_secret`, including a
payload that also carries ciphertext. The outbox parks that row for operator
review instead of delivering, deleting or rewriting it; its original payload and
stable ID remain. Refusal diagnostics contain no credential value. Current
`callback_secret_enc` destinations and signed delivery are unchanged.

Plaintext Redis registrations are also refused without clearing or copying the
original key. That retains their existing evidence only until the original TTL;
it does not claim durable recovery of those older registrations. Inventory and
drain or authorize a controlled reseal before rollout if any such legacy
commitments remain. The encrypted Redis bridge still clears only after its
outbox commit.

An operator can inventory persisted legacy rows without selecting their secrets:

```sql
SELECT count(*) FROM persistence_outbox
WHERE handler='deliver_run_callback' AND payload ? 'callback_secret';
```

Review/reseal is an explicit operational action; automatic retries do not convert
an old plaintext payload into an approved current credential. Do not paste
payloads into diagnostics, discard parked rows, or clear registration keys to
make that count smaller. Local fixture proof is separate from a hosted inventory.
