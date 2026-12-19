# Artifacts dev release — November 19, 2026

The human authorized dev deployment and hosted Artifacts verification. This candidate starts from main `52d2c1d0e2c837a6a0e4baec0ade5ca7655b012d`, retaining deployed Usage, Chat, Agent Config, integrations and the current design guidance. The shared coordinator reviewed the five-file host/lifecycle diff without a blocking finding. The Chat owner confirmed the existing renderer APIs and released its package seam.

## Scope

Adds the Artifacts catalog, details/preview, tenant and scoped availability, intake into the existing native Chat authoring bridge, draft edits, finalization, incremental MainAgent assignment and original-context return. Generation targets the exact dedicated ArtifactAuthorAgent; finalization reads canonical draft state; assignment verifies public membership before and after attachment. Original-principal fences and independent uncertain-outcome recovery remain in the domain adapter.

The shared integration adds exact Artifacts and Chat return admission, repository injection through the existing operation-session owner, and guarded root companion/navigation behavior. The existing scene registry, Usage tenant-swap lifecycle, ordinary Chat replay and Tool authoring remain in place. SDK `2.2.41-alpha.43356182732.1`, five exact Acorn archives from `63df19cca5c39657cddd0d2b42b24225785e27b3`, residual patches and shared SVG icons are unchanged. Canonical behavior approvals are unchanged.

## Verification checkpoint

- Authenticated Artifacts entry and exact return-path tests failed before shared wiring and pass afterward.
- Artifacts browser suite: 94/94 pass, including all 81 primary behaviors and supporting regressions.
- Current units: 634/634 pass. Production build, ESLint, Stylelint, lint-consumer tests and P01–P17 scene coverage pass.
- Full browser regression: 1,707/1,707 pass in eight local shards (217, 244, 219, 178, 216, 214, 210 and 209 cases). No failures or skips.
- Native synthetic review exercised intake, Chat draft, editable preview, dirty Keep, save and return at desktop and 390px. Code direction is LTR, there is no document-wide overflow, and the footer remains visible.

The repository-required `review-ui-before-push` description ran for `/configuration/artifacts` and project `agentflow-standalone`. No authenticated Bugspray server/tools were available, and plugin discovery returned no Bugspray plugin. Hosted selection, rule revisions, trace and verdict remain unverified. The script's built-in Acorn detection warning is retained; independent native review and design lint passed. No design rule was changed.

## Deployment boundary

GitHub Actions run [44549893258](https://github.com/esconsulting-io/agentflow-standalone-app/actions/runs/44549893258), frontend run [44549892605](https://github.com/esconsulting-io/agentflow-standalone-app/actions/runs/44549892605), and runtime run [44549892778](https://github.com/esconsulting-io/agentflow-standalone-app/actions/runs/44549892778) failed before steps because an Actions budget prevents further use. These are infrastructure-blocked results, not source/test passes.

Deployment used the existing authenticated Wrangler route to **agentflow-standalone-app-es-dev** / **https://standalone-dev.useagentflow.co**, from committed source **`4b2b0f840b465e8f31e6e0f65c123ee6d9856441`**, reviewed in [PR #86](https://github.com/esconsulting-io/agentflow-standalone-app/pull/86). Protected main remains unmerged while required hosted checks cannot run. No billing, branch protection, Auth0 setting or infrastructure setting changed.

The independently read live baseline was Worker version `2bba6eb9-b7d7-440f-82b2-bdd7a912e580`, serving 100% from the Usage deployment. Before upload the baseline was unchanged. The built dev configuration matched all 13 existing variables, both compatibility flags, the compatibility date and the existing custom-domain route. After upload all 13 variables still match. Active Worker **`c242ef98-8619-4ed8-9953-574b97858793`** serves 100%, tagged with the full source SHA. All **17 hosted JavaScript/CSS files** byte-match the build. The source tree was clean at deployment; later receipt and browser-helper edits do not change the deployed application.

## Actual hosted verification

The native in-app browser used existing Auth0 SSO against the hosted dev app and the actual Core-backed `standalone_dev_a` tenant, provider `standalone`, tenant scope. No HTTP interception, credential export or mock backend was used. The exact Artifacts deep link survived re-entry. The pre-deployment app had shown the placeholder and initially returned to Agents.

The actual flow passed: New artifact → Design in chat → real generated draft → native preview → invalid-JSON save protection → source and example edits → dirty Close/Keep → Save draft → independent close/reopen readback → Save artifact → automatic original-context catalog return. Catalog preview and agent instructions contain the edited source/example and durable technical type. All eight reusable saved-state acceptance checks passed, including query retention and focus return. The helper accepts a valid renderer with both a Card title and a same-named inner heading; this verification-only adjustment was exercised against the real hosted result.

An independent MainAgent view before save showed **11** artifact assignments. After finalization it showed **12**, including the new type and every prior assignment. Availability confirmation Cancel preserved the old value; off/on/off each completed with readback, and a full hosted reload retained `available: false`. Another MainAgent reload after making the type unavailable still showed the same 12 assignments.

The saved preview fits 390px without document overflow. The dirty intake navigation dialog remained visible through 1440→390→1440→390 resizes, and Keep retained its text. Browser logs contained zero ResizeObserver messages and zero error-level messages during the hosted session. Read-only Usage headline/chart data and the Tools catalog loaded successfully. Every pending operation settled. The two owned hosted tabs closed and the viewport reset; shared Auth0 SSO was preserved.

Retained QA state is explicit: new type **`567ee57b-5c55-4383-a5c2-4e57bc98cc1e`**, label **Artifacts hosted QA 4b2b0f8**, technical name **`custom_artifact_567ee57b5c554383a5c24e57bc98cc1e`**, remains **unavailable**, with its MainAgent membership retained. Existing assignments and prior QA types are preserved. This is preservation, not an exact restoration of the pre-test catalog. No delete/archive/detach was attempted.

Hosted verification covers the complete tenant-level happy path. The full adversarial, authorization, uncertain-outcome and nested-scope matrix passed locally; it was not all replayed against live data. The existing Chat transcript also displays the raw artifact marker beside its functional launch card; this shared Chat presentation observation was reported to its owner, with no renderer/package change made here. Actions and hosted Bugspray remain open limitations as stated above. Sanitized provenance and check results are in [receipt.json](./receipt.json).
