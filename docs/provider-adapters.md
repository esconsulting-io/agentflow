# Chat provider adapters

`LiteLLMService.create_chat_completion` selects a transport from the resolved provider after tenant model policy
and capability validation. Both streaming and non-streaming calls use `agentflow_core/llm/providers/chat.py`.
`create_response` retains its existing Responses transport; providers routed from that entry point to chat
completions use the same chat adapter selection.

The model catalog owns reviewed generation capabilities. Requests to the LiteLLM transport set
`drop_params=False`. Native adapters reject unrecognized top-level controls. A native request that fails
while constructing the HTTP message releases its budget hold. An accepted stream that fails later can still incur a charge.

The local chat and Responses provider limit defaults to 30. Each tenant can occupy up to 15 slots.
Bulk chat and durable jobs together can occupy up to 15, with at most 14 background calls from one tenant.
At other limits, the tenant cap is half the total rounded up and the background cap uses the remaining half,
with a minimum of one. Streaming calls keep their permits until the provider connection closes. Rate limits across
replicas are configured separately.

| Resolved provider/model family | Chat transport |
| --- | --- |
| Anthropic Claude | Native Anthropic Messages HTTP/SSE |
| Bedrock chat, including regional inference profiles | Native Bedrock Converse HTTP/AWS EventStream |
| OpenRouter | Native chat HTTP/SSE, decisions and embeddings with exact decimal receipts |
| Other chat providers | LiteLLM chat transport |

`LiteLLMService` accepts `request_timeout`; accounting and fallback token counting are always active. The retired
`enable_cost_tracking`, `enable_token_counting` and `retry_attempts` constructor controls are not supported.
Provider SDK retries remain disabled; the service owns the bounded attempt policy. Tests of unrelated stream or
trace behavior use an explicit pricing/submission fake, while billing tests retain captured plans and receipts.

The service owns tenant policy, credentials, rate-card capture, attempt admission, concurrency slots, bounded retries,
request snapshots, usage settlement, and cancellation. Adapters perform one network attempt. They do not choose a
replacement model, charge usage, or retry a request.

After model resolution, chat and Responses share message preparation, including the provenance check for replayed reasoning. Both paths price measured usage through the billing service, including completed streams. Raw receipt recovery uses the same token fields and rate card as normal settlement. Nonstream chat, Responses and post-processing failures now share the same completed-receipt handoff. It uses the captured plan, canonical token usage and billing writer once, with the same observed provider/model metadata. A paid protocol failure records its exact charge with failed status. If receipt persistence fails, the accepted attempt immediately retains unknown exposure and its hold; the original protocol/cancellation error remains primary. A flagged estimated ceiling stays unknown rather than becoming a measured charge. Settlement never reopens the provider request.

## Request and output contracts

`ChatRequest` contains the exact resolved model, canonical prepared parameters, and the shared raw `httpx.AsyncClient`.
Native adapters never receive a LiteLLM HTTP handler. The LiteLLM transport owns the chat, Responses and rerank SDK sends, translates its Responses EOF signal, and disables SDK retries on each send.
It also owns SDK configuration and per-attempt SDK-handler selection; `http_client` remains the shared pool, stale-client healing and shutdown owner. Native dispatch borrows the same raw HTTP client. `LITELLM_DEBUG` is a validated startup boolean (default false), not a runtime environment read. Provider tests patch the transport/SDK boundary rather than service-private SDK globals.
A native stream closes its response on `aclose`; it must keep a borrowed shared client open. Native transports share
`providers/http.py` for one request construction/send, HTTP rejection classification and resource ownership. An
adapter-owned client closes even when response cleanup fails; cleanup cannot replace the original rejection or
cancellation outcome. Provider encoding, signing and accepted-body parsing remain adapter-owned.

`ChatOutput`, `ChatChoice`, `ChatMessage`, `ToolCall`, and `FunctionCall` are framework dataclasses. They carry visible
text, reasoning text, signed thinking blocks, incremental tool arguments, finish reasons, and provider usage. The
LiteLLM adapter projects SDK objects once at this boundary. Native adapters produce the dataclasses directly.
No native adapter has to reproduce a LiteLLM private response class or `_hidden_params` structure.

The LiteLLM adapter decodes its id-embedded `__thought__` signature convention only for
`gemini/*` and `vertex_ai/gemini*` transports, on both messages and streamed deltas. The
framework receives a small opaque call ID plus explicit per-call replay fields. Other
provider IDs, including native Anthropic/Bedrock/OpenRouter IDs, remain opaque even when
they contain that delimiter. The shared collector never decodes provider syntax.
Signatures persist per tool request and replay on Gemini/Vertex Gemini calls; switching
providers removes that Gemini field from a copy without modifying stored history.
This does not add unlisted Vertex models to the reviewed model catalog.


`ProviderBillingEvidence` carries exact receipts, response headers and original provider usage separately from generated
content. It is excluded from `ChatOutput.model_dump()`. Usage maps retain provider cache-read/cache-write counters and
TTL breakdowns. Canonical `prompt_tokens` includes the provider's uncached input and cache-read/cache-creation tokens;
`completion_tokens` reports output. Shared accounting reads either these maps or the existing Responses objects with
the same `usage_int` accessor.

Anthropic signed thinking blocks return on replay without changing their signatures. Tool argument fragments are emitted
as they arrive, before terminal usage. Bedrock preserves explicit region/model identity and uses the same frozen credentials
for dispatch and billing identity. Bedrock sends one Converse request and reads raw cache-write TTL and served-tier evidence. OpenRouter retains exact decimal cost evidence before JSON projection can round it.

## Reasoning replay

`thinking_blocks` is the framework's provider-native replay sequence, persisted in the canonical `reasoning_artifact`
with its producing model, provider account and tool-set digest on existing assistant/tool-request parts. Anthropic/Bedrock signed blocks and OpenRouter `reasoning_details` use their own
tagged block shapes. Only OpenRouter's adapter maps its `reasoning.*` blocks to/from the native `reasoning_details` key;
other transports never receive those fields. Model/account changes, prefix-bound tool-set changes and missing historical
provenance suppress replay. The code catalog qualifies signed replay for the reviewed OpenRouter Claude Sonnet 4.6, Haiku 4.5 and Opus 4.8
routes. Other OpenRouter routes retain their separately declared artifact capabilities.

The provider-owned reducer assembles streamed text and summary fragments without combining explicit IDs/indices,
already signed text blocks, or opaque encrypted blobs. Complete nonstream sequences stay verbatim. H stores only
nonempty local reasoning artifacts; an empty sequence does not create an artifact to reconstruct later. Raw reasoning
frames still count as stream progress; encrypted data/signatures never become public text deltas. A failed/incomplete
stream cannot start tool execution.

This follows the [OpenRouter reasoning replay contract](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens#preserving-reasoning)
and its [first-party streaming reducer](https://github.com/OpenRouterTeam/ai-sdk-provider/blob/main/src/chat/index.ts).
The normal PostgreSQL `/chat` regression `test_signed_and_encrypted_reasoning_survives_tool_continuation_rebuild_and_model_switch`
uses a harmless local read sink and actual native SSE fixtures, financial admission and stored history. It proves both
a same-turn continuation and a later rebuilt turn preserve the sequence, while an Anthropic switch drops it. This is
local recorded-protocol proof, not a live-provider certification.

## Billing dimensions and snapshots

Rate-card and attempt evidence are captured from the reviewed canonical request before network dispatch. Native encoding
must preserve cost-bearing dimensions: resolved model, service tier, reasoning effort/budget, and prompt-cache TTL markers.
The native wire tests verify those transformations. Anthropic total/cache/TTL usage and Bedrock Converse usage retain their
provider evidence for settlement; adapters do not synthesize an exact receipt from token estimates.

Request snapshot `provider_request_representation` is `native_http_json_request` for native adapters and
`litellm_parameters` for the legacy transport. `provider_transport` names the adapter. The shared native HTTP boundary
observes the already encoded/signed request once, before sending: method, URL and parsed JSON body, never headers.
The receipt uses that exact attempt's usage key, including `:retry:N`, so OpenRouter correlation IDs and signed thinking
payloads match their own send. The first native attempt replaces the former pre-encoding write; retries gain their own
full receipt. Existing historical `canonical_chat_parameters` snapshots remain readable with their original meaning.

These are redacted JSON semantics, not raw HTTP bytes or authentication signatures. Existing credential redaction,
content-addressed retention and widened payload bounds remain in force. Canonical, Anthropic base64 and Bedrock image
blocks become attachment references or image digests before persistence; native pixels and authorization headers are
never stored. Original framework messages/tools remain separate for history fidelity. Snapshot capture remains best
effort and does not change retry, payment or cancellation authority; a receipt shows a prepared attempt, not proof the
provider accepted or billed it. Native encoding runs once per send and no callback can mutate its encoded bytes.
The root-authority check runs again after the awaited capture; losing the lease there prevents HTTP dispatch while
preserving the original authority-loss error.

## Local token estimates

`count_local_tokens` is the common local estimate used by context fitting, result bounds, diagnostics, topic budgets
and prepared chat admission. It raises when the tokenizer is unavailable, returns a malformed/negative value, or returns
zero for a nonempty payload. A completed stream cannot silently settle missing usage as zero when its local fallback
fails. Provider-reported usage remains the accounting authority.

The provider-owned count projection includes signed Bedrock thinking and OpenRouter text, summary and encrypted replay
payloads; the SDK counter otherwise ignores those list sidecars. It also retains the existing direct Anthropic/OpenAI
and required plaintext-reasoning handling without counting a display copy twice. Context history uses the same exact-model
replay fence as dispatch before hashing/measuring the counted form, so suppressed old-model blocks neither consume the
new model's context nor reuse stale memo entries. This projection does not change stored messages or provider input.

These are estimates, including the text proxy for opaque replay data. They do not establish a cross-provider accuracy
factor or a tokenizer-native guarantee. Existing normalized-attachment estimates and explicit admission image estimates
remain separate policies. No probe request or guessed multiplier was added to ordinary model dispatch.

Provider-supplied counting exists in the [Anthropic Messages counting API](https://platform.claude.com/docs/en/build-with-claude/token-counting)
and [Bedrock CountTokens](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_CountTokens.html).
The current `ChatAdapter` contract does not expose a provider count operation, and this change does not wire either API
or assert one for OpenRouter. Exact-count integration and calibrated safety margins need their own model/format evidence.

`test_native_replay_tokens_evict_oversized_tool_turn_and_recount_warm_memo` uses the installed offline tokenizer for
current Bedrock/OpenRouter routes over genuinely rebuilt tool history, verifies H compaction replaces the old assistant/tool
pair with its handoff while preserving the current user input, and checks fresh/warm/account-fence behavior.
Removing the projection in memory reproduces the previously observed undercount. The three-model memo parity checks and
normal funded native tool-loop/history regression protect the shared counting and dispatch boundaries.

## Failure and cancellation

Native transports use the shared errors in `agentflow_core/llm/providers/errors.py`. Only connection, rate-limit and unavailable
errors enter interactive retries. `raise_for_provider_status` retains the actual `httpx.HTTPStatusError` cause for an HTTP
rejection. The existing explicit status allowlist decides whether that rejection proves no spend. An error event inside an
accepted stream has no HTTP rejection cause and remains uncertain spend, even if its payload contains a 4xx code.

The service keeps ownership of the provider stream through cancellation and accounting finalization. A stream ending before
its provider terminal marker is a protocol failure. Cancellation/closure tests verify that responses close and the borrowed
shared HTTP pool stays usable.

## Model fallback notice

An available explicit model is the first model-policy candidate. When that choice is unavailable, the tenant waterfall can
select another capable enabled model. The configured model is not changed. The agent publishes the change before dispatch
as a timeline-only system event (`trigger_type=model_fallback`) with `requested_model`, `effective_model`, and
`fallback_reason=model_unavailable`.

The canonical persisted ID is `ctx_model_fallback_<call_id>`. The live refinement carries that same `part_id` and projected
system-event metadata, so clients can merge it with the reloaded system-event row. Repeated entry within an invocation
upserts the same event; provider retries do not create additional events.

## Verification seams

Native provider tests use real `httpx.MockTransport` requests and real SSE/AWS EventStream frames. Service-entry tests verify
production adapter selection without mocking the selector. Generic orchestration/accounting tests explicitly request the
`litellm_chat_transport` fixture when their boundary is the legacy transport. That fixture is not used by native wire tests.

Key suites are `test_anthropic_claude_thinking.py`, `test_native_anthropic_adapter.py`, `test_bedrock_claude_thinking.py`,
`test_native_bedrock_chat.py`, and `test_openrouter_exact_receipt_adapter.py`. Existing pricing, cancellation, response-format and
service-core suites cover the shared orchestration. No live paid provider request is required for these checks.

Anthropic's [Messages API](https://platform.claude.com/docs/en/api/messages) and
[streaming protocol](https://platform.claude.com/docs/en/build-with-claude/streaming) define the native wire contract.

### Bounded receipt collection after early exit

`LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT` is a positive finite total deadline (default `5` seconds) for receipt collection after
the consumer exits. The deadline covers the whole drain, including continuously arriving chunks. Drained tool decisions
remain private. At expiry the provider closes; available token/cache evidence is retained and unresolved charges keep their
existing unknown-charge accounting/hold ownership. This bound does not delay the immediate Stop response.

Agent turns own their provider-open and pre-visible stream retry budget; direct service callers retain the service's open retry owner. Native adapters and LiteLLM run one transport attempt per invocation. Provider `Retry-After` (seconds or HTTP date) takes precedence over jittered backoff. A cooldown that cannot fit inside the remaining retry or model-call budget fails with the original provider error, without another open. Cooperative Stop interrupts the wait. A Responses creation event also closes the retry window on a subsequent EOF or stall, since that generation may already be billable. Once client-visible assistant output has escaped, a transient provider failure remains a failed partial response rather than replaying paid output.

Anthropic endpoint configuration retains the existing `ANTHROPIC_API_BASE` environment contract for proxies and local provider fixtures. An explicit request `api_base` takes precedence; root, `/v1`, and complete `/v1/messages` bases target the same Messages endpoint.

Bedrock chat uses the native Converse transport. OpenRouter decisions and embeddings capture decimal receipts
from the original HTTP response bytes before the result reaches the turn or worker. Provider rejection and
missing receipts follow the same funded-attempt rules as chat.


## Streamed function input

Stream opening and iteration retain provider acceptance separately from public output. Native chat has accepted HTTP before its first SSE/event-stream frame; lazy SDK streams establish acceptance when their first provider frame arrives. The shared prefetched iterator then refuses transient read retries with `ProviderAcceptedStreamError`, retaining the original cause and unknown-charge evidence. Idle timeouts carry the same acceptance fact, so an empty public answer cannot authorize another generation. A rejected pre-acceptance HTTP request still follows the bounded shared Retry-After/open policy.

Responses function items bind their provider item ID and execution call ID to one output index. Argument frames cannot change that item, change an explicitly supplied function name, or reuse an execution call ID at another index. Incremental arguments reach the Agent immediately; an explicit argument-done frame completes argument aggregation without duplicating its final suffix. `ToolCall.arguments_complete` is framework progress evidence and is excluded from completion response serialization. It does not authorize execution.

The Agent publishes transient `tool_progress` deltas keyed by call ID, with `input_index`, UTF-8 `input_bytes` and, when supplied, `arguments_complete`. These frames contain no argument values: incomplete JSON cannot be redacted reliably. Tool display visibility and parent/root scope remain attached to each frame. Abort progress carries the existing terminal outcome and execution status so live consumers close the preview. A disconnected consumer recovers the durable conversation; these pre-dispatch previews create no execution request or result rows.

Only a successfully completed model response can reach tool dispatch. Responses `incomplete`, `failed` and premature EOF terminate before dispatch even after arguments are done. The Agent also rejects tool calls accompanying `length` or `content_filter` finishes. Argument streaming does not replace raw-event heartbeat accounting: a reasoning-only stream can remain healthy without public chunks, while a genuinely silent provider must still time out.

## Batch boundaries

`execute_operation` resolves the operation configuration and uses the public `build_message_builder` shared with provider batches. `BatchLLMService` preserves item indexes and build failures; `create_batch_completion` owns bounded immediate fan-out through ordinary admitted provider calls. Its direct Python concurrency argument must be a positive integer before any task can wait on its semaphore. A cancelled item retains its cancellation signal after the gathered siblings settle; it is never treated as a result dictionary or proof of zero spend. Durable provider batches own submission identity, polling leases and late/partial billing receipts.

Both strategies use `parse_batch_json_response` for the existing JSON/fence projection. Each caller retains its public per-item error envelope. Builder failures return bounded redacted diagnostics and omit raw exception tracebacks. Saved results keep the existing accepted fence forms, including the historical leading JSON fence with trailing prose. Provider submission/polling and immediate fan-out retain their separate lifecycle and accounting contracts.

Ordinary OpenAI indexing and retrieval use the same single-send client as bounded memory calls. Cohere and Bedrock route through a single-send HTTP handler that borrows the shared pool when present. A transient provider failure reaches the accounting layer before any caller can retry. Each new logical attempt needs its own admission and receipt.

Embedding and reranking transports bypass SDK response caches. Reusing a prior usage receipt after a new admission would charge twice for one provider send. Core's tenant-, model- and credential-bound query cache returns matching vectors before admission. New indexing and reranking requests that reach transport make their own provider requests.

## Explicit preview token counting

Prompt Builder refresh uses the shared local estimator with the resolved agent/tenant model and available tool schemas. Its explicit **Count with provider** action sends that permission-scoped preview (including supported attachments) to a provider count API. It does not generate an answer or measure a complete conversation run. The response labels the model and local/provider estimate; a failed count preserves the last accepted preview in the UI.

Only the native Anthropic adapter currently exposes the optional free `InputTokenCounter` capability. It uses the Messages encoder, frozen tenant credentials and shared HTTP pool, with RPM/capacity admission, a 30-second bound and one attempt. Generation-only fields are removed; unsupported fields and URL/file-source media are refused before send. Base64 image/PDF inputs are supported. Free count requests create no paid attempt or fabricated usage receipt. Ordinary history fitting, result bounding and automatic preview refresh never make count API calls.

Bedrock runtime CountTokens and mantle count endpoints have different model routing, authentication and supported request fields. No Bedrock or OpenRouter count capability is inferred from their generation support. Additional routes need their own wire qualification. Anthropic documents counts as estimates and imposes separate rate limits; local HTTP fixtures qualify the integration, not live model accuracy.

Native Anthropic and OpenRouter chat credentials come only from the resolved
provider account. Their `extra_headers` reject `Authorization` and `x-api-key`
case-insensitively before request capture or HTTP dispatch; alternate headers
must not change the payer of an already admitted attempt. Noncredential beta
and application-routing headers remain supported. This restriction also applies
to Anthropic's explicit token-count endpoint through the same native transport.

Service construction does not configure LiteLLM or allocate a provider pool.
Native requests acquire the shared pool directly. Hosted startup explicitly
creates that same pool for bounded connection prewarm, without constructing an
SDK HTTP handler. SDK chat, Responses, rerank, nonnative embeddings and the
LiteLLM batch submit/poll/cancel paths configure SDK settings at dispatch.
The existing HTTP module still owns pool reuse, stale-client healing and close;
Responses/generic SDK HTTP consumers borrow its handler only when needed.
Local counting and code-owned price lookups require no network setup.

## Receipt settlement ownership

Provider transports return native receipts. `agentflow_core.llm.billing.provider_usage_recording`
settles raw chat/Responses and embedding receipts through the same captured charge
plan, exact pricing and durable ledger writer used by streamed completions. The
module also owns the redacted usage and observed response identity metadata shared
by stream and completed-response paths. It does not import the transport service.

`agentflow_core.llm.billing.dispatch_admission` owns request admission and funding before
send. `agentflow_core.budget.provider_dispatch_attempt` owns durable dispatch phases
and unknown outcomes. `agentflow_core.llm.billing.usage_recording` owns the canonical usage
writer and transactional outbox handoff. The transport service calls these owners;
there is no second accounting facade or independent balance in the transport.

Accounting failures after a completed request retain unknown-outcome evidence.
An existing protocol or cancellation error remains primary. Exact embedding unit
prices remain Decimal values, and missing provider receipts retain the admitted
ceiling rather than settling zero. Existing receipt/pricing, native HTTP and real
PostgreSQL regressions cover this ownership boundary. Unit collaborators replace
the canonical billing writer, so stream and completed-response paths share the
same test seam. Embedding caller tests replace the provider adapter rather than
an SDK function that some providers do not call.
