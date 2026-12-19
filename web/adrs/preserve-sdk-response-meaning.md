# Preserve server distinctions when mapping SDK responses

## Context

The pinned SDK turns some missing values into defaults, coalesces budget fields and converts timestamps. Those transformations can erase evidence the app needs to display permission and configuration correctly.

## Decision

- Cost validates reporting and budget facts from the wire where the typed result is lossy. Preserve explicit null caps, known absence of a scoped override, unknown fields and missing dimensions as distinct states. An explicit lack of live budget authority can still allow reporting. Zero spend requires a supplied total.
- Guardrails verifies IDs and available model facts before defaulting. The scalar editor preserves configurations it cannot render. An allowed ID stays usable when optional presentation data is unavailable.
- Skills validates the captured wire timestamp once. The SDK already turns the typed field into a Date.
- Preserve old, unavailable Model Access IDs as saved policy intent. Model probes require fresh complete credentials. Expose safe metadata such as credential suffixes, and keep provider allowlists distinct from tenant embedding selection.
- Mentions keeps actual diagnostics and requires explicit support flags. Emit the bounded Core source configuration. Empty choice rows are placeholders, invalid nonblank rows need validation, and duplicate names are allowed. Draft mapping leaves immutable identity and availability intent with their own operations.
- Agent configuration lists specialists alongside its reserved MainAgent, which is always on. Respect Core display-name override precedence and preserve unexposed nested policy values from a current read before saving. Scoped availability and parent delegation are independent settings.
- Chat recovery keeps interactions already observed in the live stream when a saved checkpoint omits them. Core can mark a run complete before its last approval or question reaches the saved timeline. Wait for a checkpoint that includes those interactions before replacing the live turn so pending actions remain visible during recovery.
- MCP and Integration read models retain public metadata only. Tools reports public availability separately from effective private configuration. Tool execution supplies invalid JSON as the original string when matching the source runtime contract.

## Consequences

The app can distinguish inheritance, unknown authorization and genuine zero without suggesting the operator replace a value the server did not return. Raw capture adds a second decoding path while the SDK types are lossy. Remove that path as the corresponding SDK results preserve these distinctions.

[Cost mapping](../src/lib/cost-sdk-data.ts) · [Guardrails repository](../src/lib/sdk-guardrails-repository.ts) · [SDK follow-up](https://linear.app/synclyus/issue/ES-989/replace-standalone-wire-capture-with-lossless-sdk-response-types)
