# Static model catalog

`models.json` is AgentFlow's reviewed, code-owned candidate catalog. It is
loaded at process import without database or network access. Extension model
policies are composed on top of it; tenant configuration, credential billing
scope, provider entitlement/access, and AgentFlow runtime capabilities still
decide whether a candidate is selectable and dispatchable.

The initial catalog is a mechanical JSON representation of AgentFlow's existing
71-model static `_CANONICAL_REGISTRY`. Matching facts were checked against Pi's
published `@mariozechner/pi-ai` 0.73.1 catalog. Exact package, source revision,
capture date, and SHA-256 provenance are recorded in `models.json` without
shipping Pi's much larger raw catalog. `PI_LICENSE` contains the upstream MIT
license.

This is intentionally a one-time snapshot. Runtime does not import Pi, contact
Pi, or refresh this data. Updating catalog contents is a normal reviewed code
change and release; update automation is outside this cutover.

Pi does not represent every AgentFlow pricing and execution distinction. Each
JSON model definition therefore owns the complete existing `ModelSpec`
execution contract: temperature and Top P bounds, supported sampling inputs,
reasoning controls and mechanism, output/context limits, verbosity, tool,
vision, JSON-object and JSON-schema support, prompt caching and TTLs, pricing tiers, and
catalog metadata. Per-model `upstream` metadata identifies a matching Pi entry
when one informed the reviewed AgentFlow definition.

The October 7, 2026 refresh adds current direct-provider chat releases using
the first-party sources recorded on each new entry. Existing tenant model
enablement and agent/helper selections do not change. GPT-6 sampling controls
remain unavailable in AgentFlow because the current capability contract cannot
express their dependence on reasoning being disabled. Sonnet 5.5's
`between_tools` mode is not exposed as disabling thinking: the model still
thinks between tools.

Direct-provider encoders preserve reviewed native controls even when the
pinned LiteLLM model map has not learned a release yet: OpenAI reasoning
models use `max_completion_tokens`, while adaptive Claude models use
`thinking` and `output_config` for effort and structured output. Reviewed
OpenAI, Gemini, and xAI reasoning controls also bypass LiteLLM's model-map
support lookup, preserving the native effort parameter in provider requests.
Adaptive Claude registers its reviewed reasoning and output-config capabilities
through LiteLLM's public model registration API; this does not register pricing.

Gemini 3.8 Flash uses its published introductory rates through December 31,
2026. Its entry records the next Standard rates for the January 1 pricing
refresh; runtime does not apply a date-based price change automatically.

The October 27 review rechecks the ten current direct-provider releases against
their first-party sources, including GPT-6 Astra and Claude Fable 5.1. Sonnet
5.5 cache reads cost $0.10 per million tokens. The model entries record the
review date and supporting URLs. Regression
coverage checks the resulting usage charges, not just the catalog fields.
Gemini 3.5 Flash-Lite also disables sampling controls in AgentFlow because
Google documents `temperature`, `top_p`, and `top_k` as ignored on that model.
Migration `0284_gemini_flash_lite_sampling` removes previously saved Top P
overrides only for that model so strict agent hydration remains valid.
Grok 4.7 records its published 20% Batch discount in both context tiers; the
higher tier begins at exactly 200,000 prompt tokens.

The November 17, 2026 review covers GPT-6.2 Astra, GPT-6.2 Sol, GPT-6.1 Terra,
and Claude Fable 5.2 from the first-party sources recorded on each entry. New
tenants start with them enabled; existing tenant selections do not change.
OpenAI publishes no default reasoning effort for GPT-6.2 Astra or Sol, so their
provider default is unrecorded. Neither GPT-6.2 model has a published Flex
table, so billing rejects Flex usage for them; GPT-6.1 Terra records its
published Flex rates. OpenAI lists Chat Completions as a supported endpoint for
all three and requires the Responses API only for tool calling, so none is
marked Responses-only. Claude Fable 5.2 cache reads cost $0.20 per million
tokens (2.5% of input), and its adaptive thinking cannot be disabled.

As of November 17, 2026 the catalog carries no direct-Anthropic Claude Opus 4,
Opus 4.1 or Sonnet 4 route: Anthropic retired them on the Claude API (Opus 4
and Sonnet 4 on June 15, 2026, Opus 4.1 on August 5, 2026). Bedrock's Sonnet 4
route remains. Migration `0350_retire_claude_4_direct_models` moves saved
choices of those ids to Anthropic's recommended replacements, Claude Opus 4.8
and Claude Sonnet 5.5.

As of November 17, 2026 the catalog carries no Gemini 2.5 Pro or Gemini 2.5
Flash route: Google deprecated both, and from December 1, 2026 Google routes
API requests for them to Gemini 3.8 Flash and Gemini 3.5 Flash-Lite
respectively, billed at those models' rates. Gemini 2.5 Flash-Lite is not
deprecated and remains. Migration `0351_retire_gemini_2_5_models` moves saved
choices of the two ids to those routing targets.

## Service-tier pricing

`cost_per_1k_tokens` and `long_context_cost_per_1k_tokens` are the Standard
tables; `long_context_token_threshold` selects between them. Every other
service tier (`batch`, `flex`, `priority`) is priced only from the entry's
`service_tier_cost_per_1k_tokens` and, above the threshold,
`long_context_service_tier_cost_per_1k_tokens`. There is no provider-wide batch
multiplier and no derived long-context tier: a request on a tier the entry has
no table for, in the selected context tier, fails closed. The provider-batch
rate card enumerates exactly the tiers each entry carries, and cache-write
meters exactly its `supported_prompt_cache_ttls`.

Each table records the provider's published per-token prices:

- OpenAI: the Batch and Flex rows of the pricing page, short and long context
  (cache writes are the 30-minute write column). GPT-6.2 Astra, GPT-6.2 Sol and
  GPT Image 1.5 have no Flex row. GPT-5.4 Mini and Nano publish no long-context
  prices. GPT-5.5 Pro publishes no long-context Batch or Flex price and no
  cached-input price for either; GPT-5.4 Batch and Flex cache hits are $0.13
  per million tokens as published.
- Anthropic: Batch input and output as published; cache hits and 5-minute
  cache writes apply the model's cache multipliers to the Batch input price,
  which Anthropic documents as stacking. Claude Haiku 5.5 carries both context
  tiers. Every direct Anthropic model accepts 5-minute and 1-hour cache writes.
- Google: the Batch, Flex and Priority tables as published, including the Batch
  context-caching price (equal to Standard for Gemini 2.5 Flash-Lite, 3 Flash
  Preview and 3.1 Pro Preview; $0.015 per million tokens for 3.5 Flash-Lite
  Batch and $0.02 for its Flex). Google publishes no Batch table for Gemini 3.1
  Flash Image, and its pricing page no longer lists Gemini 3.5 Flash, so
  neither carries one.
- xAI and OpenRouter calls settle from provider-reported cost; Grok 4.7's
  table records its published 20% Batch discount. Bedrock entries carry no
  Batch table.

## Adding a model

Add one entry under `models` with its complete `spec` (and `upstream` when a
Pi entry informed it), including a service-tier table for every tier the
provider publishes for that model. The catalog digest (`code:<sha256>`, the
pricing version stamped on usage rows and model-spec rate cards) is computed at
load from the normalized `models` object, so it changes with every entry edit.

`spec.replays_reasoning_on_tool_turns` marks a model whose provider requires an
assistant tool-call turn's `reasoning_content` to be sent back on the next
request (OpenRouter DeepSeek V4 Pro and Flash).

`aliases` (required list on every entry, possibly empty) holds the provider
ids that resolve to the entry for lookup only: OpenAI dated snapshot ids, with
and without the `openai/` prefix, and the undated friendly id of a dated
canonical id. Aliases are unique across the catalog and never a canonical id.

`default_enabled` (required boolean on every entry) puts the model in the
initial selection for new tenants. Existing tenants keep their saved selection,
so adding an entry never grants access to them automatically.

## Response-format capabilities

`supports_json_object_response_format` and `supports_json_schema_response_format`
are independent execution capabilities. Schema support does not imply support
for arbitrary JSON objects. Unknown capabilities default to false; both agent
configuration and runtime model selection enforce the selected mode.

JSON-object support was reviewed on 2026-10-08 against provider documentation
and AgentFlow's pinned LiteLLM 1.88.6 adapters:

- [OpenAI](https://developers.openai.com/api/docs/guides/structured-outputs#json-mode) and
  [Mistral](https://docs.mistral.ai/studio/conversations/structured-output/json_mode)
  expose JSON-object mode separately from schema constraints.
- [xAI](https://docs.x.ai/developers/model-capabilities/text/structured-outputs)
  describes generic mode as well-formed JSON. A live Grok Responses request
  returned an array under `json_object`, so its object-only capability is false.
  Its independent schema support is unchanged.
- [Claude](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
  and [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html)
  expose constrained schemas. Their pinned generic `json_object` adapter path
  supplies no output constraint, so JSON-object support is false.
- [Gemini](https://ai.google.dev/api/generate-content) maps generic JSON mode to
  `application/json`, which permits arrays. Live Gemini and Llama OpenRouter
  requests returned arrays under `json_object`; those routes are false for the
  object-only contract. Their existing schema support remains independent.
- OpenRouter Qwen 3.7 Max also returned an array in JSON mode. Muse Spark's route
  could not be verified because of an account gate, and GPT-OSS Safeguard returned
  no content for an array request. Those object capabilities remain false;
  Qwen3 235B A22B Thinking passed the probes, but its provider documentation does
  not guarantee structured output in thinking mode; its object capability is
  false. Mistral's documented object mode remains enabled; live verification
  was unavailable because its upstream endpoint returned rate-limit errors.
- OpenRouter candidates require a published `/api/v1/models` `response_format`
  parameter and a reviewed object-capable route. The parameter alone is not
  evidence of object enforcement. Claude, Gemini, and Llama routes remain false
  for generic objects; absent or unverified capabilities are false.
  Requests require compatible endpoints with the native
  [require_parameters](https://openrouter.ai/docs/guides/features/structured-outputs)
  routing option so an endpoint cannot silently ignore the format.
- OpenRouter's DeepSeek V4, MiniMax M3, Kimi K3, and GLM 5.2 list the parameter,
  but object-only enforcement on those routes was not verified. Their object
  capabilities are false. This does not change their independent schema flags.
  In particular, [MiniMax's own provider verifier](https://github.com/MiniMax-AI/MiniMax-Provider-Verifier/blob/main/m3_format_check/docs/m3_text_cases.md)
  reports no native M3 JSON mode, and [Qwen's model documentation](https://www.alibabacloud.com/help/en/model-studio/qwen3-235b-a22b-thinking-2507)
  reports no structured output for that thinking model. Accepting a parameter or
  passing a few prompts is insufficient to declare object enforcement.

Changing a capability requires reviewing the provider and pinned adapter path;
updating LiteLLM alone does not establish that a format is enforced.

Regression coverage protects independent object/schema capabilities, model-only
and format-only saves, removal of incompatible saved formats, code-defined agent
authoring, tenant model selection, and native format parameters surviving provider
preflight. Agent execution coverage also rejects arrays, prose, and Markdown
before streaming or persisting a final formatted response. The shared SPA picker
and its owners cover incompatible saved selections and agent-format changes
without silently switching models.

JSON mode also requires an explicit JSON instruction on OpenAI. Both chat
completions and Responses requests supply the same object instruction, including
Responses continuations using `previous_response_id`. Transport coverage uses
ordinary prompts without the word JSON, so it catches missing instructions as
well as dropped native format parameters. A real fresh/chained Responses probe
confirmed that the keyword must appear in input messages: the separate
`instructions` field alone was rejected by OpenAI. Both corrected requests
returned valid objects through the pinned adapter. Provider model-not-found errors stay
provider failures rather than being presented as missing conversations.

## OpenRouter reasoning controls

The October 10, 2026 review restores the native reasoning controls published in
[OpenRouter's model metadata](https://openrouter.ai/api/v1/models). The prior
static cutover marked supported routes unsupported, hiding their picker controls
and rejecting valid eval candidates. Each reviewed route records the metadata
entry hash and capture date under `upstream.reasoning_source`. The focused
fixture retains the published reasoning fields and full-response hash; no network
refresh happens at runtime. Mandatory reasoning remains mandatory, and models
without published effort choices expose only the supported enable/disable controls.
Pricing, response-format capabilities, sampling, and tenant enablement are unchanged.
