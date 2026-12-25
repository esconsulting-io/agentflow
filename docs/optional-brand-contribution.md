# Optional Brand contribution

Brand remains in the Core wheel as the first-party `agentflow_core.first_party.brand`
contribution. Install `agentflow-backend[brand]` for its website extraction dependencies.
The default composition selects Brand and Model Council; an explicit
`AGENTFLOW_FIRST_PARTY_MODULES` selection controls which are loaded. An empty selection
disables both. The existing descriptor-only `AGENTFLOW_DEFAULT_CONTENT_ENABLED=false`
profile also defaults to an empty selection. Explicit first-party selection takes
precedence over that generic content switch.

Brand can also be selected through `AGENTFLOW_EXTENSION_MODULES`, including a module
that exports the exact same descriptor object. Selecting that descriptor twice is
idempotent. A different descriptor claiming the same ID is rejected. Hooks inspect
actual descriptor identity, never a Python path prefix or a similarly named customer pack.
Selected Brand without its extra fails registration before tenant bootstrap writes.

The structured `brand_profile` and tenant asset storage are Core features. Removing
Brand preserves those rows and keeps manual GET, update and reset available. Company
context can continue using those facts. Website changes do not schedule Brand autofill
when Brand is absent, and already queued autofill work checks availability before
fetching. Explicit regeneration returns HTTP 503 with `code: brand_unavailable`.
No website fetch or model call is attempted in that state.

Every profile HTTP response exposes the read-only boolean `autofill_available`.
Profile updates reject attempts to author that field. The SPA uses this capability
for regeneration controls, scan feedback and website-save copy, so disabled
installations never infer a scan from a changed website. SDK and SPA readers retain
an explicit bridge for published older hosts: an omitted field means the old
always-enabled Brand contract. Present null, string or numeric values are invalid.

At tenant convergence, removing Brand marks its known managed system skill inactive.
The stored body, reference files and assignment rows remain intact. User-selected and
user-disabled grants retain their provenance and activation decision. Re-enabling
Brand renders current saved facts and restores catalog access through the existing
active grants. It does not enroll an unassigned agent or reactivate a user-disabled
grant. This uses the existing skill catalog and resource convergence; no migration
or second registry is involved.

An independent base or customer static `agentflow_core/bundled/skills/brand/SKILL.md` is ordinary skill
content and remains available when the first-party Brand descriptor is absent.
Profile changes do not overwrite it, and name alone does not mark it as managed.
A `.j2` skill needs the selected Brand renderer and extra; unsupported templated
content fails preflight before profile, asset or catalog writes. Raw Jinja is never
stored as rendered content.

The regression coverage exercises actual HTTP and PostgreSQL disable/save/re-enable
transitions, including an empty shipped-skill set, user grant decisions, preserved
body/files and independent static content. The browser receipt uses a local Vue
composition with the actual SPA `BrandProfile.vue`, `BrandAssetsSection.vue`, shared
text inputs and API consumers, plus substituted layout/button primitives and mounted
Core HTTP backed by disposable PostgreSQL. It proves manual profile and website
save/reload, disabled regeneration and absent scan feedback. A separate native
service composition verifies the explicit unavailable response. Neither claims
full hosted SPA authentication, full application styling or deployment.

This is an installation composition change. Existing consumers that retain the
default Brand contribution must install the `brand` extra before adopting the
candidate. Preparing these sources does not publish a package, change a consumer
pin, migrate a hosted tenant or deploy an installation.
