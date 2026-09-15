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
vision and JSON-schema support, prompt caching and TTLs, pricing tiers, and
catalog metadata. Per-model `upstream` metadata identifies a matching Pi entry
when one informed the reviewed AgentFlow definition.
