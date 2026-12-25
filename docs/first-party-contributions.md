# Optional first-party contributions

Model Council and managed Brand rendering/autofill have one implementation/content
owner under `agentflow_core.first_party`. They ship in the Core wheel as selectable
`AgentFlowExtension` contributions. They use the existing loader, registration,
content discovery and tenant convergence contracts.

| Contribution module | Owned behavior | Retained Core contracts |
| --- | --- | --- |
| `agentflow_core.first_party.model_council` | Hidden Council agent, orchestration, personas, role/prompts, tool/default grants and artifact definition | Generic model/panel configuration, execution, artifacts/history and published agent/tool import facades |
| `agentflow_core.first_party.brand` | Website extraction, managed renderer and Brand skill/templates | Structured profile/assets, manual editing, authorization/routes and published service imports |

`AGENTFLOW_FIRST_PARTY_MODULES` is an ordered comma-separated selection of those
exact module paths. Omitted selects both, Brand then Council. An explicit empty
value disables both. Duplicate, malformed and unknown selections fail startup.
The existing descriptor-only `AGENTFLOW_DEFAULT_CONTENT_ENABLED=false` profile
defaults to an empty first-party selection; an explicit first-party selection takes
precedence over that generic content switch.

A descriptor may also be selected through `AGENTFLOW_EXTENSION_MODULES`, including
an alias exporting that same descriptor object. Exact identity overlap is
idempotent; a different owner claiming the same extension ID fails. Feature
availability follows the actual composed descriptor, including customer selection.
Selected first-party content retains framework precedence after installation base
content. Customer-only descriptor content retains extension precedence. Each root
is discovered once. `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED` continues controlling
its existing generic content-pack directories.

Install `agentflow-backend[brand]` when selecting Brand. `extruct` and `tldextract`
are optional extra dependencies; plain Core installation omits them. Enabled Brand
without the extra fails registration before tenant bootstrap writes. Default
source development and production Docker compositions retain both contributions
and their dependencies. Shared default-release dependency snapshots include the
Brand extra; consumer pins and deployment remain separate adoption decisions.
BeautifulSoup, `tinycss2` and `trafilatura` still serve generic Core features.

Council registers its unchanged hidden agent/tool/artifact identifiers and grants
only when selected. Scanning bundled agents/tools imports its lazy public facades
without activating it. Existing generic tool convergence archives an unavailable
system tool while preserving user assignment provenance; historical artifact and
conversation rows are retained. An unavailable system agent cannot be silently
constructed as a generic replacement. Queued work must use a composition that
still supplies its accepted capabilities; disabling a capability does not grant
permission to replay an unknown side effect or substitute a different tool.

Brand storage and manual edits remain available without managed Brand. Disabled
Brand suppresses autofill and explicit regeneration reports `brand_unavailable`.
Managed skill/grant and independent customer content behavior is detailed in
[Optional Brand contribution](optional-brand-contribution.md).

There is no second distribution owning overlapping files, no replacement registry
and no historical migration change. Public facades retain import identity while
single-owned implementations move. Bytecode-only residue in former skill/artifact
folders is skipped; malformed or empty definition directories still fail.

Regression ownership: fresh-process loader probes cover default, explicit and
same-descriptor overlap; actual installed-wheel profiles exercise plain Core with
missing Brand dependencies, explicit dependency refusal and selected profiles.
Council PostgreSQL tests own seating, moderation, cancellation and persisted
artifacts. Brand PostgreSQL/API tests own disable/save/re-enable, grant provenance
and manual save/reload. These are local qualifications; they do not publish a
package, change consumer pins or deploy an installation.
