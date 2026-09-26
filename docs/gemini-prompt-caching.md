# Google Gemini prompt caching

AgentFlow's direct Google route uses Gemini's implicit prompt caching. Gemini
2.5 and newer models decide when a repeated prefix is reusable; the caller
does not create a cache resource or choose a time-to-live. Google's
`cachedContentTokenCount` is normalized by the pinned LiteLLM adapter and is
then priced from the model catalog's `cached` rate. A cache hit therefore
reduces the input charge without changing the request or conversation
contents.

Keep large, common content at the start of the request. AgentFlow already
keeps agent and tenant-static prompt blocks before mutable per-turn context,
and puts the current turn on the user message. This ordering gives Gemini a
stable prefix while keeping current page and turn data fresh.

Explicit Gemini context caching is intentionally not requested by AgentFlow.
The normal route sends one ordinary completion request with no `cache_control`
markers or explicit `cachedContents` resource name; the regression test pins
that request shape. Explicit resources carry storage and lifetime costs and
need create, lookup, expiry, and invalidation ownership. The current LiteLLM
explicit-cache integration can also paginate cache lookup requests before
creating a resource, so this scope does not claim a bounded explicit-cache
lifecycle or verify its provider billing. The catalog consequently leaves
Gemini's `cache_write` rate unset because AgentFlow does not initiate that
operation. If a provider ever reports a write field, the existing billing
layer treats the unsupported bucket as an estimated ceiling.

Run the deterministic provider-boundary regression with:

```bash
uv run pytest tests/component/llm/test_gemini_prompt_cache.py --no-cov -q
```

For an opt-in live check, export a direct Google key and run the bounded
synthetic probe:

```bash
GEMINI_API_KEY=... uv run python scripts/manual/gemini_prompt_cache.py
```

The probe defaults to the currently available direct
`gemini/gemini-3.6-flash` model. Set `GEMINI_PROMPT_CACHE_MODEL` to another
direct `gemini/` model when the provider's model inventory changes. It sends
at most two requests with a generated cache-sized prefix and a small output
cap, stopping on the first error or missing/invalid prompt-token usage. It
prints only prompt, cached-read, and cache-write counters. A non-zero `cached_tokens` value on the second request
demonstrates a provider cache hit; zero is still a valid provider response
because implicit caching is best effort.

References:

- [Gemini context caching](https://ai.google.dev/gemini-api/docs/caching)
- [Gemini explicit and implicit caching details](https://ai.google.dev/gemini-api/docs/generate-content/caching)
