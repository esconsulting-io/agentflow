---
title: JavaScript Website Knowledge Base Crawling - Plan
type: fix
date: 2026-07-13
artifact_contract: ctx-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ctx-plan-bootstrap
delivery_scope: project
execution: code
deepened: 2026-07-13
---

# JavaScript Website Knowledge Base Crawling - Plan

## Goal Capsule

Make website knowledge-base ingestion produce useful documents for JavaScript-rendered sites such as `syncly.us`, while leaving the existing static HTML path fast and preserving the crawler's safety and scope controls.

The implementation is governed, in order, by this Product Contract, the Key Technical Decisions below, the repository's active conventions, and provider documentation. Stop and reopen planning if the managed renderer cannot meet the public-URL, response-size, timeout, or credential-isolation constraints without weakening SSRF protections.

This is a multi-repository project: AgentFlow owns crawler behavior, tests, status propagation, and telemetry; AgentFlow infrastructure owns the renderer secret and environment configuration. The implementing branch must remain focused on this work, and abandoned experiments must not remain in the final diff.

## Product Contract

### Summary

Website ingestion currently treats a page title as sufficient content. For a client-rendered shell, the raw HTML contains a title and an empty application mount, so the job completes successfully with a single unusable chunk. Add a content-sufficiency gate and a managed JavaScript-rendering fallback, then feed rendered HTML into the existing extraction and crawl pipeline.

### Problem Frame

`syncly.us` returns a small Vite-style HTML shell with an empty `#root` element and module scripts. The current crawler fetches raw HTML with `aiohttp`, extracts the title, finds no body text or links, and accepts the 46-byte title as a document. The background job therefore transitions to `completed` instead of surfacing that ingestion produced no meaningful content.

This is a general crawler capability gap, not a `syncly.us` data issue. Any site whose meaningful DOM appears only after JavaScript executes can produce the same false success.

### Actors

- A1. Knowledge-base administrator creates or previews a website knowledge base and expects searchable content rather than a title-only artifact.
- A2. AgentFlow operator provisions and monitors the shared rendering provider without exposing credentials or sensitive URL data.
- A3. AgentFlow search consumer relies on `completed` to mean that ingestion produced at least one usable document.

### Requirements

#### Content acquisition and quality

- R1. Static HTML pages with substantive extracted content must continue through the existing direct-fetch path without invoking the rendering provider.
- R2. The crawler must classify title-only and client-rendered application shells as insufficient rather than accepting them as documents.
- R3. When a public page needs JavaScript rendering, the crawler must request rendered HTML from the configured provider and pass that HTML through the existing metadata, content, and link extraction logic.
- R4. A seed page that remains insufficient after rendering must fail ingestion; it must not create a title-only chunk or transition the knowledge base to `completed`.
- R5. Links discovered in rendered HTML must obey the existing same-origin, include/exclude pattern, maximum-page, maximum-depth, crawl-delay, and normalization behavior.

#### Safety and reliability

- R6. Every seed and discovered URL must pass the existing public-address validation before either static fetching or remote rendering. Static redirects must retain the current per-hop checks, and rendered responses must be rejected unless Browserless's reported final URL remains in the allowed crawl scope and its reported target IP is public.
- R7. The renderer integration must use a fixed server-controlled endpoint and secret, bounded timeouts, the existing 2 MB HTML limit, a concurrency cap, and transient-only retries.
- R8. Renderer credentials and response bodies must never appear in logs, errors, document metadata, or API responses.
- R9. A render failure on the seed page must be terminal, while a render failure on a discovered page may produce a partial crawl with a recorded crawl error when usable documents already exist.

#### Lifecycle and operations

- R10. Create, preview, and refresh must share the same sufficiency and fallback behavior, while preserving their existing lifecycle semantics and index-safety guarantees.
- R11. Existing `processing_status` and `processing_error` fields must communicate background creation failures; no SPA contract change is required.
- R12. Operators must be able to distinguish static fetches, renderer fallbacks, rendered successes, rendered insufficiency, and provider failures through bounded-cardinality logs and metrics.
- R13. The capability must be configurable by environment and rolled out in development before production without site-specific code or flags.

### Key Flows

- F1. Static ingestion: validate URL -> fetch static HTML -> extract substantive content -> crawl eligible links -> index documents -> mark completed.
- F2. Rendered ingestion: validate URL -> fetch static shell -> classify as render-required -> request rendered HTML -> extract content and links -> crawl within existing limits -> index documents -> mark completed.
- F3. Terminal seed failure: validate URL -> classify static shell -> renderer unavailable, times out, or returns insufficient HTML -> emit actionable error -> preserve zero-document state -> mark background creation failed.
- F4. Partial discovered-page failure: index at least one usable page -> a later page needs rendering -> rendering fails -> record `crawl_errors` -> retain the usable crawl and preserve unseen documents during refresh.
- F5. Preview: run the same crawler without persistence -> return usable samples on success, a `502` response with a redacted actionable detail for terminal renderer/insufficiency failures, or existing warning fields for partial crawl errors.

### Acceptance Examples

- AE1. Given a conventional server-rendered page with body text and same-origin links, ingestion does not call the renderer and produces the same eligible pages and chunks as today.
- AE2. Given the raw `syncly.us` application shell and rendered HTML containing its public page content and navigation, ingestion invokes the renderer, discovers rendered links, produces multiple meaningful chunks, and completes without special-casing the domain.
- AE3. Given a title-only seed page and no renderer configuration, preview does not return a successful 46-byte sample and background creation ends in `failed` with an actionable `processing_error`.
- AE4. Given a renderer timeout, provider 429/5xx, or response over 2 MB, the request ends within configured bounds, the token is redacted, and the failure follows the seed-versus-discovered-page rule in R9.
- AE5. Given rendered HTML that still has no substantive body content, ingestion rejects it as insufficient instead of accepting title or metadata text.
- AE6. Given links that appear only after rendering, existing origin, include/exclude, depth, page-count, normalization, and crawl-delay controls still determine which pages are fetched.
- AE7. Given a refresh that renders one usable page and fails on a later page, the response reports crawl errors and existing unseen documents are preserved.
- AE8. Given a fully static site while the provider is unavailable, ingestion succeeds because the renderer is never needed.

### Success Criteria

- A development-environment smoke crawl of `https://syncly.us` produces substantive content and more than the title-only chunk observed on 2026-07-13.
- Unit and endpoint tests prove all eight acceptance examples without making live provider calls.
- Static-site behavior and crawler safety tests remain green.
- Development telemetry shows fallback reason, outcome, and duration without credentials or full URL paths.
- Production enablement occurs only after the development smoke crawl and error-rate checks pass.

### Scope Boundaries

In scope:

- Public, unauthenticated websites that require JavaScript to expose meaningful HTML.
- A server-wide managed rendered-HTML provider configured by environment.
- Shared behavior across creation, website preview, and refresh.
- AgentFlow and its deployment configuration.

Out of scope:

- Authenticated pages, cookies supplied by tenants, CAPTCHA or anti-bot bypass, and Browserless `/unblock` behavior.
- Replacing AgentFlow's crawler, extraction, chunking, or indexing semantics with a provider-owned crawl abstraction such as Firecrawl.
- Running Chromium inside the AgentFlow Fargate task.
- SPA changes, knowledge-base job-queue redesign, changes to `syncly.us` hosting, or general crawler deduplication work.

### Dependencies

- A Browserless endpoint and token for each enabled environment, with approved regional/data-handling configuration.
- Secrets Manager and ECS task-definition wiring through the existing `service_secrets` and `service_environment` inputs in `esconsulting-io/agentflow-infra`.
- The provider must support returning rendered HTML for a public URL within the configured timeout and response-size limits.

## Planning Contract

### Key Technical Decisions

- KTD1. Use a static-first fallback, not renderer-first crawling. Static pages retain current latency and cost, while JavaScript execution is reserved for responses that fail the content-sufficiency gate. This realizes R1-R3.
- KTD2. Detect insufficiency from extraction evidence, not a domain allowlist or one byte threshold. Document usability depends on substantive non-title text; render-required evidence combines unusable text with signals such as empty common mount roots and executable/module scripts. Link discovery remains an independent result: an unindexable static navigation page may still enqueue eligible links, matching current behavior. Legitimate short static pages must not be rejected solely for being short.
- KTD3. Use Browserless's rendered HTML Content API behind a narrow AgentFlow adapter. The provider returns HTML, so AgentFlow continues to own extraction, link discovery, crawl limits, and indexing. Firecrawl is rejected because it would replace more crawler semantics, and in-process Playwright is rejected because untrusted browser execution requires sandbox controls that ECS Fargate cannot supply through `dockerSecurityOptions`.
- KTD4. Keep URL authority in AgentFlow. Validate every requested URL with `assert_url_fetch_allowed` before provider submission, use a fixed HTTPS provider base URL, and never accept request-level provider endpoints, headers, cookies, or credentials. Validate Browserless's `X-Response-URL`, `X-Response-IP`, and `X-Response-Code` before accepting HTML: the final URL must remain in the crawler's allowed host/netloc, the reported IP must pass `is_public_ip`, and the target status must be successful. The managed provider is an outbound content dependency, not a way to bypass the crawler's public-URL policy; production approval must also confirm the vendor's own private-network/SSRF controls because AgentFlow cannot inspect each provider-side subresource hop.
- KTD5. Represent an unusable seed as an exception from the shared source. Background creation already translates general initialization exceptions into `processing_status=failed`; preview surfaces the exception synchronously; refresh preserves the existing index because replacement/deletion only follows a usable crawl.
- KTD6. Preserve partial-crawl semantics after the first usable document. Discovered-page failures append structured `crawl_errors`; refresh therefore keeps unseen documents, matching the existing safety behavior.
- KTD7. Add provider configuration at the application boundary: `BROWSERLESS_BASE_URL` as nonsecret environment configuration and `BROWSERLESS_TOKEN` as a secret. Timeouts, concurrency, and enablement defaults belong in typed settings with conservative bounds.
- KTD8. Emit low-cardinality outcome telemetry. Metrics and structured logs may include environment, fetch mode, fallback reason, provider outcome, status family, and duration bucket; they must not include tokens, rendered bodies, or full URL paths.

### High-Level Technical Design

```mermaid
flowchart TD
    A["Candidate public URL"] --> B["Existing URL safety validation"]
    B --> C["Existing static HTTP fetch"]
    C --> D["Extract metadata, body text, and links"]
    D --> E{"Substantive content?"}
    E -- Yes --> F["Return static page result"]
    E -- No, shell evidence --> G{"Renderer configured?"}
    E -- No, no shell evidence --> H["Do not emit page; retain eligible links"]
    G -- No --> I["Renderer-required error"]
    G -- Yes --> J["Browserless rendered HTML adapter"]
    J --> K["Re-run the same extraction and link logic"]
    K --> L{"Substantive content?"}
    L -- Yes --> M["Return rendered page result"]
    L -- No --> N["Rendered-content-insufficient error"]
    F --> O["Existing crawl queue and limits"]
    M --> O
    H --> O
    I --> P{"Usable documents already collected?"}
    N --> P
    P -- No --> Q["Fail create, preview, or refresh"]
    P -- Yes --> R["Append crawl error and keep partial crawl"]
```

The renderer adapter returns only rendered HTML plus provider timing/status metadata. `WebsiteKnowledgeSource` remains the orchestration owner: it validates URLs, decides when fallback is needed, reuses one extraction path for static and rendered HTML, and applies the existing crawl queue. Content assessment and discovered links are separate outputs: `sufficient`, `render_required`, and `insufficient` decide whether to emit or render the page, while every fetched HTML response can still contribute eligible links. After the crawl exhausts, zero substantive documents is a terminal ingestion failure.

### Implementation Constraints

- Preserve `fetch_text_with_safe_redirects` and current redirect validation on the static path.
- Apply the same maximum decoded HTML size to static and rendered responses; stop reading as soon as the limit is exceeded.
- Use a bounded provider navigation wait suitable for client-rendered content, initially `networkidle2` within the overall render timeout. Reject images, media, and fonts to reduce cost without blocking scripts, stylesheets, fetch, or XHR needed to build the DOM.
- Retry only connection failures, timeouts, 429, and provider 5xx responses with a small bounded attempt count and jitter. Do not retry 4xx configuration/authentication errors.
- Limit concurrent provider calls per AgentFlow process so simultaneous crawls cannot exhaust task memory, sockets, or provider quotas.
- Keep provider response parsing and error sanitization isolated from crawl policy.
- Do not log query strings or provider authorization URLs. If URL visibility is required for debugging, log only normalized host and a one-way hash of the canonical URL.
- Preserve current document IDs and metadata shape except for additive internal metadata such as `fetch_mode` and `render_fallback_reason` when it is safe and useful.
- Mock provider responses in tests. The automated suite must not depend on Browserless availability or credentials.

### System-Wide Impact

- Lifecycle: `queued -> processing -> completed|failed` remains unchanged, but `completed` now requires at least one substantive source document.
- Preview: the synchronous endpoint must distinguish a provider-required failure from a successful empty preview and retain existing crawl-warning output for partial results.
- Refresh: no stale document deletion may occur after a terminal or partial rendered crawl failure; current `crawl_errors` and empty-index protections remain authoritative.
- Performance: static pages incur only classification work; rendered pages add provider latency and cost. Concurrency and page caps bound amplification.
- Security and privacy: full public URLs are sent to Browserless. Deployment approval must cover provider region, retention, and data-processing terms before production enablement.
- Frontend: existing failed-state and `processing_error` presentation is sufficient, so no `snc-spa` change is planned.

### Sequencing

1. Define and test content sufficiency independently of provider behavior.
2. Build the renderer adapter and its configuration/error contract.
3. Integrate fallback into the crawler and lifecycle entry points.
4. Add telemetry and operational documentation.
5. Provision development configuration, run the `syncly.us` smoke test, then promote to production.

### Risks and Mitigations

- Provider outage or quota exhaustion could block JavaScript sites. Mitigate with static-first routing, bounded retries, clear failures, metrics, and a disable switch that leaves static ingestion usable.
- A weak classifier could render too many sites or continue accepting shells. Mitigate with fixture-driven positive and negative examples and telemetry on fallback reasons.
- Remote rendering may follow subresource requests outside the seed origin. Mitigate by sending only validated public page URLs, configuring the provider to reject unnecessary resource types where supported, and documenting that Browserless—not the AgentFlow VPC—performs page subresource fetching.
- Rendered DOM can be very large or slow. Mitigate with response streaming limits, provider/client timeouts, existing crawl caps, and per-process concurrency control.
- Provider behavior or API shape may change. Pin the supported request/response contract in adapter tests and keep provider-specific code out of the crawler.
- External data handling may delay production. Treat security/vendor approval as a production rollout gate, not as permission to substitute an in-task browser.

### Sources and Research

- Current crawler and lifecycle: `framework/knowledge/sources/website.py`, `framework/knowledge/kb_persistence.py`, `app/endpoints/knowledge_bases/create_from_url.py`, `app/endpoints/knowledge_bases/preview.py`, and `app/endpoints/knowledge_bases/refresh.py`.
- Existing safety and endpoint coverage: `tests/unit/knowledge/test_website_url_safety.py` and `tests/unit/endpoints/test_create_from_url_safety.py`.
- [Browserless Content API](https://docs.browserless.io/rest-apis/content) documents rendered HTML responses and token authentication.
- [Browserless request configuration](https://docs.browserless.io/rest-apis/request-configuration) documents resource rejection and per-request browser behavior.
- [Playwright Python Docker guidance](https://playwright.dev/python/docs/docker) recommends a separate user and custom seccomp profile when crawling untrusted sites.
- [Playwright network guidance](https://playwright.dev/python/docs/network) documents request interception and the service-worker caveat for blocking requests.
- [Amazon ECS container definition](https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html) states that Docker security options are not valid for Fargate tasks, shaping KTD3.

## Implementation Units

### U1. Define the substantive-content contract

Goal: prevent title and metadata shells from becoming documents while preserving legitimate static pages.

Requirements: R1, R2, R4; acceptance examples AE1, AE3, AE5, AE8.

Files:

- `framework/knowledge/sources/website.py`
- `tests/unit/knowledge/test_website_url_safety.py`

Approach:

- Separate HTML parsing/extraction from the decision to accept a page.
- Introduce an internal assessment result with `sufficient`, `render_required`, and `insufficient` outcomes plus a bounded reason code; keep discovered links outside that classification.
- Base `sufficient` on substantive extracted body text, excluding title/description-only output.
- Base `render_required` on the absence of substantive output plus client-shell evidence such as empty common app mounts and executable/module scripts.
- Keep ambiguous non-shell empty pages `insufficient`; do not spend provider capacity without render evidence, but continue to enqueue any eligible links they expose.

Test scenarios:

- A normal static article is sufficient and retains its title and body.
- A short but meaningful static page is sufficient without a byte-count-only rule.
- A Vite/React shell with a title, empty `#root`, and module script is render-required.
- Metadata-only and truly empty HTML are insufficient.
- An unindexable static navigation page still queues eligible links, and the overall crawl succeeds when those links lead to substantive documents.

Verification:

- Focused knowledge-source tests pass and demonstrate no title-only document is emitted.

Dependencies: none.

### U2. Add the managed rendered-HTML adapter

Goal: encapsulate Browserless authentication, request bounds, response validation, and sanitized failures behind a provider-neutral crawler interface.

Requirements: R3, R6-R8, R13; acceptance example AE4.

Files:

- `framework/knowledge/sources/browserless.py` (new)
- `config/settings.py`
- `.env.sample`
- `tests/unit/knowledge/test_browserless_renderer.py` (new)

Approach:

- Add typed settings for enablement, fixed base URL, token, timeout, maximum concurrent renders, and bounded retry count.
- Implement an async renderer client that posts a validated public URL to Browserless `/content`, requests HTML with the bounded navigation/resource policy above, streams the response under the 2 MB limit, validates `X-Response-URL`, `X-Response-IP`, and `X-Response-Code`, and returns HTML with sanitized timing/status metadata.
- Use a process-local semaphore around provider calls.
- Map configuration/auth errors, transient provider failures, timeouts, and oversized responses into typed internal errors that never include the token, request body, provider authorization URL, or rendered HTML.

Test scenarios:

- Successful HTML response is returned with safe metadata.
- Missing configuration produces a renderer-unavailable error without making a request.
- Timeout, 429, 5xx, 4xx auth failure, invalid content type, missing or unsafe final-target headers, target-site non-success status, and oversized response follow their retry and error contracts.
- Concurrent calls respect the configured limit.
- Exception text and captured logs do not contain the token or HTML body.

Verification:

- Adapter tests pass with a mocked HTTP transport and zero live network calls.

Dependencies: U1 defines the caller's fallback boundary but U2 can be implemented in parallel after its interface is agreed.

### U3. Integrate static-first rendering with crawl and lifecycle behavior

Goal: make create, preview, and refresh use the same fallback and failure semantics while preserving existing crawl limits and partial-refresh safety.

Requirements: R3-R5, R9-R11; flows F1-F5; acceptance examples AE2-AE8.

Files:

- `framework/knowledge/sources/website.py`
- `framework/knowledge/knowledge_base.py`
- `app/endpoints/knowledge_bases/create_from_url.py`
- `app/endpoints/knowledge_bases/preview.py`
- `app/endpoints/knowledge_bases/refresh.py`
- `tests/unit/knowledge/test_website_url_safety.py`
- `tests/unit/endpoints/test_create_from_url_safety.py`

Approach:

- Inject or construct the renderer at the knowledge-source boundary from typed settings.
- After the static fetch and assessment, call the renderer only for `render_required`, then reuse the same parser, extractor, link discovery, metadata construction, and queue logic on returned HTML.
- Annotate page metadata with `fetch_mode` and a bounded fallback reason.
- Raise an actionable terminal error when the seed produces no substantive document; let the existing background-job handler persist `failed` and `processing_error`.
- For later page failures after usable content exists, append a structured crawl error and continue.
- Map terminal renderer and rendered-insufficiency errors in website preview to HTTP `502` with a redacted stable detail, rather than returning a successful title-only sample or an unhandled `500`. Preserve warning output for partial crawls and continue mapping unsafe user URLs to `400`.
- Keep refresh's current empty-result and `crawl_errors` protections so the prior index is not deleted on incomplete results.

Test scenarios:

- Static content bypasses the renderer even when it is configured.
- A shell invokes the renderer once and rendered links enter the existing crawl queue.
- Rendered links still obey origin, include/exclude, depth, page-count, delay, and URL safety rules.
- Static links remain crawlable when their source page has no indexable body and no render-required evidence.
- Seed render failure causes background status `failed`, skips registry/agent assignment, and stores a redacted actionable error.
- Preview rejects a required-render failure and returns usable rendered samples on success.
- Preview returns `502` for typed terminal renderer/insufficiency errors, `400` for unsafe input, and `200` plus warnings for partial results.
- A later render failure records `crawl_errors` while returning earlier usable documents.
- Refresh with partial rendered errors preserves unseen document IDs; refresh with no usable documents preserves the complete existing index.

Verification:

- Focused crawler and endpoint suites prove every lifecycle branch without frontend changes.

Dependencies: U1 and U2.

### U4. Add telemetry and operator guidance

Goal: make fallback use, provider health, and false-success prevention observable without leaking secrets or high-cardinality URL data.

Requirements: R8, R12, R13; acceptance examples AE2-AE4.

Files:

- `framework/knowledge/sources/website.py`
- `framework/knowledge/sources/browserless.py`
- `framework/observability/metrics.py`
- `docs/deployment.md`
- `.env.sample`
- relevant focused unit tests for metrics and log redaction

Approach:

- Emit counters for static success, fallback requested, rendered success, rendered insufficient, renderer unavailable, timeout, provider error family, and oversized response.
- Emit provider duration with bounded tags using the repository's existing observability helpers.
- Add one structured crawl-summary event containing page counts by fetch mode and bounded error counts.
- Document settings, secret handling, expected failure messages, dashboard queries, and the development-to-production rollout checklist.

Test scenarios:

- Each fallback outcome increments the expected metric once.
- Logs and metric tags contain neither provider token nor full page URL/query string.
- Crawl summary distinguishes all-static, mixed, and terminal-render-failure runs.

Verification:

- Focused telemetry tests pass and operator documentation names every new setting and rollout gate.

Dependencies: U2 and U3.

### U5. Provision and roll out the rendering dependency

Goal: enable rendered crawling safely in development, validate the real failing site, and promote only after operational gates pass.

Requirements: R7, R12, R13; acceptance examples AE2-AE4 and AE8.

Repositories and configuration:

- `esconsulting-io/agentflow-infra` environment configuration using existing `service_secrets` and `service_environment` inputs
- Environment-scoped Secrets Manager entries for the Browserless token
- Development and production AgentFlow ECS service configuration

Approach:

- Select the approved Browserless region/plan and record data-handling plus vendor SSRF/private-network-control approval before production.
- Store `BROWSERLESS_TOKEN` in Secrets Manager and inject only its ARN through `service_secrets`; set `BROWSERLESS_BASE_URL` and bounded nonsecret settings through `service_environment`.
- Deploy the backward-compatible application code with rendered fallback disabled, then enable development configuration and crawl `https://syncly.us` using normal knowledge-base creation.
- Verify meaningful documents, rendered link discovery, final processing status, provider latency/error metrics, and absence of secret/URL leakage.
- Test the static-site bypass and a forced provider failure before production enablement.
- Promote the same configuration shape to production with an environment-specific token. Roll back provider incidents by disabling rendered fallback while leaving static crawling available; roll back application code only if static behavior regresses.

Test scenarios:

- Development `syncly.us` crawl produces substantive multi-page or multi-chunk content rather than the 46-byte title-only result.
- A representative static site succeeds while the renderer is disabled or unavailable.
- Invalid development credentials produce the documented failed status and redacted error.
- Provider dashboards and AgentFlow metrics agree on request count and broad outcome class during the smoke window.

Verification:

- Development rollout evidence is captured before production configuration changes, and production health is observed through the first successful rendered crawl.

Dependencies: U1-U4, provider/vendor approval, and infrastructure access.

## Verification Contract

Run focused checks during implementation:

```bash
uv run pytest tests/unit/knowledge/test_website_url_safety.py tests/unit/knowledge/test_browserless_renderer.py tests/unit/endpoints/test_create_from_url_safety.py -m "not slow and not real_api and not live" --no-cov
uv run ruff check framework/knowledge/sources config/settings.py app/endpoints/knowledge_bases tests/unit/knowledge tests/unit/endpoints/test_create_from_url_safety.py
uv run ruff format --check framework/knowledge/sources config/settings.py app/endpoints/knowledge_bases tests/unit/knowledge tests/unit/endpoints/test_create_from_url_safety.py
uv run pyright
```

Before the AgentFlow PR is ready:

```bash
make test-unit
```

The PR must also pass the repository CI jobs, including the production Docker build. Automated verification uses mocked provider responses; live Browserless behavior is verified only in the development rollout gate.

Operational verification must record:

- one static-site bypass;
- one successful rendered `syncly.us` crawl with substantive output;
- one renderer failure with redacted status propagation;
- AgentFlow and provider request/outcome counts for the smoke window;
- confirmation that no production enablement occurred before development gates passed.

## Definition of Done

- R1-R13 and AE1-AE8 are traceable to passing tests or rollout evidence.
- Static pages retain their existing direct-fetch behavior and do not consume renderer quota.
- A title-only or client-rendered shell cannot produce a completed knowledge base without substantive content.
- JavaScript-rendered public pages reuse existing extraction, link, scope, and indexing semantics.
- Seed failures, partial crawl failures, preview failures, and refresh preservation behave as specified.
- Renderer calls are bounded by validation, timeout, response-size, retry, and concurrency controls.
- Credentials and rendered bodies are absent from logs, metrics, errors, and metadata; new renderer telemetry and errors contain no full URL paths, while canonical page URLs remain in document metadata for source attribution and link behavior.
- AgentFlow code, focused tests, unit suite, lint, formatting, type checks, CI, and production Docker build are green.
- Deployment documentation and environment configuration are complete, with vendor/data-handling approval recorded for production.
- Development smoke evidence proves the original `syncly.us` failure is fixed without domain-specific code.
- Production is enabled only after development verification, and the first production rendered crawl is observed.
- No SPA change, in-task browser experiment, Firecrawl replacement, unused dependency, dead code, or abandoned configuration remains in the final changes.
