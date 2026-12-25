# Model catalog

`models.json` is AgentFlow's reviewed, code-owned model catalog: one entry per
chat or image-generation model AgentFlow can describe, price, and dispatch.
`agentflow_core/llm/model_registry.py` loads it at import, with no database or
network access, validates every entry, and turns each `spec` into a
`ModelSpec`. Changing the catalog is a normal reviewed code change and release;
nothing refreshes it at runtime.

The catalog only makes a model a candidate. Extension model specs and
replacements are composed on top of it, and tenant model selection, credential
billing scope, provider access, and runtime capability checks still decide
whether a candidate is selectable and dispatchable.

Other files here:

- `operations.json`: published prices for non-chat operations (embedding,
  rerank), keyed by model id.
- `PI_LICENSE`: the MIT license of the Pi model catalog
  (`@mariozechner/pi-ai`). Many entries' facts were checked against a pinned
  Pi package; `source` in `models.json` records its package, revision and
  hashes. Pi is not shipped or contacted at runtime.

## Entry shape

The loader validates each JSON entry with `CatalogEntry`. To export its JSON Schema for an editor or CI tool, run:

```bash
uv run python -c 'import json; from agentflow_core.llm.model_registry import CatalogEntry; print(json.dumps(CatalogEntry.model_json_schema(), indent=2))'
```

Each key under `models` is a canonical provider-qualified id
(`provider/model`). Every entry has exactly these fields, all required:

- `spec`: every `ModelSpec` field, explicitly. Optional values are written as
  `null` or an empty list, never omitted, so a missing fact cannot pick up a
  dataclass default. This covers context and output limits, temperature and
  Top P bounds, supported sampling parameters, the reasoning capability
  contract (`reasoning`, every field) and `thinking_mechanism`, text verbosity,
  tool, vision, JSON-object and JSON-schema support, prompt caching and its
  TTLs, the rate tables, and `released_at`.
- `aliases`: provider ids that resolve to the entry for lookup only, such as
  OpenAI dated snapshot ids (with and without the `openai/` prefix) and the
  undated friendly id of a dated canonical id. Aliases are unique across the
  catalog and never a canonical id. Supported-model lists stay canonical.
- `default_enabled`: whether the model is in the initial selection for new
  tenants. Existing tenants keep their saved selection, so adding an entry
  never grants them access.
- `upstream`: where the facts came from. `kind` names the source; a Pi-matched
  entry records the Pi `provider`, `model_id` and `entry_sha256`; a
  first-party review records `reviewed_at` and `source_urls`. OpenRouter routes
  record the reviewed `/api/v1/models` metadata hash under `reasoning_source`.

The catalog digest (`code:<sha256>` of the normalized `models` object) is the
pricing version stamped on usage rows and model-spec rate cards, so it changes
with every entry edit.

## Pricing

All rates are USD per 1,000 tokens, written as decimal strings. A rate table
has exactly the buckets `input`, `output`, `cached` and `cache_write`. `input`
and `output` are required; `null` in `cached` or `cache_write` means the model
or route publishes no rate for that operation. Billing prices such usage at a
conservative ceiling and flags it as an estimate.

`cost_per_1k_tokens` and `long_context_cost_per_1k_tokens` are the Standard
tables; `long_context_token_threshold` selects between them. Every other
service tier (`batch`, `flex`, `priority`) is priced only from the entry's
`service_tier_cost_per_1k_tokens` and, above the threshold,
`long_context_service_tier_cost_per_1k_tokens`. There is no provider-wide
multiplier and no derived tier: a request on a tier the entry has no table for,
in the selected context tier, fails closed. The provider-batch rate card
enumerates exactly the tiers each entry carries, and cache-write meters exactly
its `supported_prompt_cache_ttls`.

Each table records the provider's published prices:

- OpenAI: the Batch and Flex rows of the pricing page, short and long context
  (cache writes are the 30-minute write column). A model without a published
  row has no table for that tier.
- Anthropic: Batch input and output as published; cache hits and 5-minute
  cache writes apply the model's cache multipliers to the Batch input price,
  which Anthropic documents as stacking. Every direct Anthropic model accepts
  5-minute and 1-hour cache writes.
- Google: the Batch, Flex and Priority tables as published, including the
  context-caching price.
- xAI and OpenRouter calls settle from provider-reported cost. Bedrock entries
  carry no Batch table.

## Capabilities

- `supports_json_object_response_format` and
  `supports_json_schema_response_format` are independent: schema support does
  not imply support for arbitrary JSON objects. Either is true only when the
  provider documents the mode and AgentFlow's pinned LiteLLM adapter path
  enforces it; a route that accepts the parameter but can return arrays or
  prose is false. Agent configuration and runtime model selection both enforce
  the selected mode.
- `supported_sampling_params` lists each sampling control the provider
  honours; an empty list sends none. A model that ignores sampling controls, or
  supports them only when reasoning is off, lists none.
- `reasoning` is the full reasoning contract. Mandatory reasoning stays
  mandatory, and a model without published effort choices exposes only its
  enable/disable controls.

## Adding a model

1. Add one entry under `models`, keyed by the canonical provider-qualified id,
   with every field above. Copy a current entry of the same provider and
   change every fact from the provider's first-party documentation.
2. Add a service-tier table for every tier the provider publishes for the
   model, and nothing for tiers it does not.
3. Record the sources in `upstream` (`reviewed_at`, `source_urls`).
4. Set `default_enabled` for whether new tenants should start with it.
5. Run `uv run pytest tests/unit/framework/test_model_registry.py
   tests/unit/framework/billing --no-cov`; the loader rejects incomplete or
   mistyped entries at import.


The `embedding_models` section of `models.json` owns embedding names, context windows, and release metadata.
Financial settlement selects embedding and rerank rows in `operations.json` by exact provider-qualified ID.
OpenRouter embedding settlement uses its provider receipt.

The `supported_openai_cache_retention` field lists accepted values of the legacy OpenAI retention parameter.
The transport omits the parameter when the catalog declares no values. A deployment override must be supported
by the selected model. Newer cache-write TTL controls have their own billing semantics.
[OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)


Routed Claude chat entries declare their accepted cache-control TTLs in the catalog.
The same entries govern context marking and TTL validation. [OpenRouter prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching#cache-ttl-options)


Embedding vector and request capabilities live in `agentflow_core/llm/embedding_dimensions.py`, independently from
transport metadata. `embedding_compatibility.json` freezes the native widths from the `litellm==1.111.0` wheel's
bundled backup map, including the source file SHA256 and exact source-key/provider attribution. The recorded wheel
RECORD checksum was verified. It preserves 78 source width entries under 101 attributable qualified routes;
identical bare/qualified Vertex entries retain both source keys. The runtime does not import LiteLLM or inspect its
mutable model-cost map to resolve these capabilities.

Additional explicit Core entries preserve curated OpenRouter and documented Voyage routes. Input types and output
resizing are declared per exact route. No suffix matching or model-name substrings grant capabilities to a different
provider. Existing case-insensitive lookup remains for known Core IDs only; extension declarations use exact keys.
The compatibility map is historical behavior, not a promise that each provider currently makes that model available.
Known routes registered by an extension without a capability override retain their frozen width. A model unknown
to both catalogs must declare its capabilities rather than borrowing another route's metadata.

An extension declares its own model using `ModelSpec(embedding=EmbeddingCapabilities(native_dimension=768,
document_input_type="passage", query_input_type="question"), ...)`, importing `EmbeddingCapabilities` from
`agentflow_core.llm.embedding_dimensions`. The existing contribution registry validates provider/route ownership.
A declaration with `accepts_dimensions=True` promises support for the requested width, including the framework's
1536-wide storage request. Fixed-width vectors at or below 1536 remain zero-padded; wider fixed-width vectors are
still refused. Capability entries do not add selectable models, grant access, alter pricing or change saved indexes.

Provider references: [Voyage text embeddings](https://docs.voyageai.com/docs/embeddings),
[Cohere Embed](https://docs.cohere.com/docs/cohere-embed),
[Bedrock Cohere v4](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v4.html),
[Azure OpenAI embedding models](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure?pivots=azure-openai).
