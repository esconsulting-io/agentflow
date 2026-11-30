# Retry a failed conversation turn

`POST /api/v1/conversations/{conversation_id}/turns/{message_id}/retry` accepts only delivery options:

```json
{"stream": true, "verbose": false}
```

It uses the same JSON/SSE response and recovery identities as agent chat. It resolves the original agent and accepted execution input on the server, preserving the original user part and failed run while admitting one new run. Normal users and machine callers with `agentflow:agent:chat` must retain conversation write access and be the original turn actor. The agent's current access, configuration, resource policy and funding rules are rechecked by the ordinary start service. The explicit execution inputs remain the accepted ones.

New acceptances record their explicit top-level execution field set alongside the existing request receipt. Reconstruction validates only those recorded fields: an omitted option must not become an explicit null/default. Delivery identifiers and credentials are not recovered from the receipt. Callback secrets and raw bearer credentials are not persisted there. No migration is needed; the metadata is additive.

Completed, superseded, non-owned and uncertain-effect turns are refused. A competing retry cannot create another active successor. Ordinary chat's retry admission rechecks the retained input, latest run, user part and ownership under the existing conversation/root fencing. Unknown provider charges and interrupted tool effects retain their existing accounting/replay rules; a retry never proves the first attempt spent zero.

Historical receipts without a recorded field set return HTTP409 with `X-AgentFlow-Error-Code: turn_recovery_required` and `detail.reason: accepted_field_set_unavailable`. They cannot establish original field presence. The existing explicit `/agents/{agent_id}/chat` retry contract remains available to a client that retained a supported original request; do not invent that request from defaults or unrelated conversation state. Missing/corrupt audit receipts (including old flat request-only receipts and malformed current field sets) retain `accepted_input_unavailable`. Clients should otherwise show the refusal, not fall back to a new turn.

Regression ownership: `test_failed_turn_retry_endpoint.py` covers explicit field restoration, forbidden execution overrides, historical refusal, concurrent admission, original actor and machine scope. The existing `test_retry_answers_the_original_question_after_its_completed_tool` exercises real model/tool HTTP, changed current tool policy, canonical successful retry, completed refusal and immutable original transcript/run identity. These local fixtures do not qualify hosted authentication or fleet rollout.
