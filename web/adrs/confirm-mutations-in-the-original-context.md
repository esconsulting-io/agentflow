# Confirm mutations with an independent read in the original context

## Context

A write may commit before the browser receives a response. Repeating it or using a matching label can alter the wrong record or duplicate an operation. In-flight work can outlive the view that started it.

## Decision

- Capture the original actor, scope, resource identity and repository with each operation. Keep enough session-owned state to reconcile it after a route or tab changes. Retire private state on session change. Where a preview journal lives in page memory, disappearance of the journal proves nothing about server cancellation or persistence.
- Treat an acknowledgement as receipt of a request. Confirm state through an independent read of the captured record or relation. Use a complete inventory to establish deletion and a server receipt or accepted ID to identify a creation. Never infer the new ID from a matching key or label. An unchanged confirmed baseline can permit another deliberate attempt. A supported idempotent creation retry reuses its original key.
- Retain a known accepted Knowledge Base ID as pending when readback fails. A legacy list read cannot prove whether an unknown write created a particular record. Submissions include only fields for the active validated source. File confirmation and search ownership outlive the respective tab or form. A changed search draft keeps the previous submitted result until the next run.
- Keep Integration and MCP journals limited to original public identities, fingerprints, receipts and public outcomes. Credential bodies and upstream errors stay out of the journal. Resolve an uncertain write before checking a connection-test result. Reviewing a lost test request can release its repeat guard without establishing success. Confirm both scopes before beginning a scoped write.
- Apply the same identity rule to Skills and Artifacts authoring. Reconcile attachment absence before an explicit retry and reread the created item before trying an unfinished marker. A failed or unconfirmed send keeps its original context and repeat guard.
- Scope independent reads to their owner and request. A response after unmount or a superseding request cannot replace accepted state. A cancelled Usage consumer cannot cancel another consumer's read. The installed MCP collection owns the error shown when refreshing saved servers.

## Consequences

The UI can show “could not confirm” while the server action is still possible or already applied. Recovery requires a current source read and, where appropriate, explicit confirmation from the operator.

[Knowledge Base creation](../src/lib/knowledge-base-creation.ts) · [Mentions mutations](../src/lib/mentions-mutations.ts) · [Integration recovery](../src/composables/useIntegrationSettings.ts)
