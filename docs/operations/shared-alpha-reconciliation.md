# Shared Core alpha reconciliation

`alpha/shared` (renamed to `main` in stage 0 of `docs/releasing.md`) was the integration branch for Honeycomb
and Syncly Core alphas. Its initial anchor is the unchanged Syncly integration head
`4be57a8d6a0da39072390c65c44abfbe76ef8b3c`, including the unpublished E1/E2/E4
history changes from #2555. The reconciliation belongs in a reviewed PR against
that branch. Creating the anchor does not merge this PR or publish a package.

[Machine-readable baselines](shared-alpha-baselines.json) record both consumers'
current extensions commits, adopted releases, source SHAs, immutable artifact
hashes, historical migration heads and legacy integration heads. The baselines
are alpha 174 for Syncly and alpha 175 for Honeycomb. Alpha numbers alone do not
establish ancestry or compatibility.

## Preservation decisions

Keep Syncly's deliberate removals, as explicitly requested: managed wiki storage,
deterministic guardrails and OpenWeather. Also retain its existing calculator
removal, unified artifact revision path, current agent availability contract,
model waterfall and other reviewed integration changes. Do not resurrect removed
implementations merely because they occur in the older Honeycomb tree.

The following records how every commit unique to the Honeycomb branch is handled.
An inherited fix is reviewed through its current implementation and regressions,
not by replacing modern files with their older versions.

| Honeycomb change | Shared implementation and verification surface |
| --- | --- |
| #2097 bounded chat preparation and fresh configuration | Retain current preparation, prompt caches and credential resolution; preparation checkout, prompt lifecycle, credential cache and read-efficiency regressions. |
| #2098 continuous durable financial delivery | Retain current accounting/outbox workers, snapshots and persisted evidence; restore the immutable financial-projection index revision. Outbox, dispatch and receipt tests cover delivery. |
| #2099 atomic dispatch admission before Redis | Retain current provider-attempt/funder admission implementation and its dispatch/admission/accounting regressions. |
| #2186 reduced idle polling | Retain current outbox/recovery polling and worker controls with their existing regressions. |
| #2083 scoped catalog saves without activation | Restore ordinary saves on never-activated tenants (`inactive`, revision 0), with fresh ownership resolution. Preserve Syncly's explicit deactivation hold (inactive with a positive revision), operator classification and shared/exclusive writer locks. Test all three scopes, missing/conflicting ownership, support files, bounded queries and concurrent deactivation. |
| #2199 admin access to unavailable agents | Preserve the current unified catalog contract: administrators can inspect unavailable agents with `include_unavailable`; unavailable agents cannot run. Do not restore the superseded execution bypass. |
| #2082 reconnect after OAuth client changes | Restore user-grant invalidation, pending-flow invalidation, stored-secret replacement checks and client-setup fingerprints. Preserve current discovery/access projection and resource handling. Real database regressions cover client changes and stale flows. |
| #2206 provider-owned scope access | Retain current provider policies, scope lifecycle checks, runtime partitioning and selected-scope regressions. Verify both consumers' extension compositions. |
| #2209 original failures in runtime-injected tools | Retain the current separate `call_args` copy; trusted runtime objects do not enter persisted/failure input diagnostics. Existing tool-runtime tests cover the contract. |
| #2063 redact sandbox credential echoes | Restore exact/URL/JSON-escaped credential redaction before public results, deltas, caches and exports, including secrets retained by warm workers. Preserve current worker deadlines, protocol errors and kill behavior. Exercise real local Deno workers with fictional provider responses. |
| #2064 About You permissions | Retain current own-user settings authorization and customer scope tests. |
| #1967 selected index-job funding | Retain current trusted background-job scope/funding payloads and knowledge-source action regressions. |
| #1988 PNG pixels and tenant funding | Retain current vision input/funding contracts and vision/source-creation regressions. |
| #2065 citation source locators | Retain current context aggregation, citation metadata and retrieval packing regressions. |
| #2067 unavailable knowledge-search feedback | Retain current retrieval readiness and typed preparation/error paths, with retrieval-mode and request preparation regressions. |
| #2239 KB assignments outside edited scope | Retain current agent resource assignment services and scope/handoff regressions. Do not revive the removed management endpoint module. |
| #2334 explicit BYO activation | Retain current provider-save versus source-activation separation, session lifetime and tenant policy tests. |
| #2336 nullable budget cap intent | Preserve exact saved intent and immutable policy data; reconcile the two identical DDL bodies without adding duplicate columns. Seeded upgrade checks verify the saved amount and known/unknown contract. |
| #2341 first-use user projections | Retain current always-enforced first-use admission and Redis/accounting tests; retain the immutable legacy synchronization-function revision. |
| #2418 public evaluation runs | Retain current public evaluation APIs, persistence, judges, environments and modern runtime contracts. Keep all six immutable legacy evaluation revisions and reconcile their identical canonical counterparts. |
| #2469 skip a pending question | Restore `{ "answers": {} }` as a skip for live blocking requests. Preserve durable non-blocking questions, answer validation, late-response behavior and follow-up delivery. |
| #2554 save individual question items | Bring forward item IDs, optimistic revision checks, monotonic revisions and atomic item edits; use the current environment registry and return the committed replacement snapshot. Exercise authorization, conflicts, concurrent saves and sibling preservation against PostgreSQL. |

## Migration bridge

The graph retains the 391 Syncly revisions and all 10 Honeycomb-only revisions,
then joins them at `0374_shared_alpha`. Existing migration files on the Syncly
line and the 10 imported Honeycomb files are unchanged.

Seven pairs have identical executable Python but different revision IDs. The
manifest binds both files of each pair to exact SHA-256 values. The Alembic
planner retains both histories, runs that DDL once and records the equivalent
revision through Alembic's normal version-row transaction. It does not reset or
stamp a database, inspect for a table and guess that a revision ran, swallow DDL
errors or modify the historical migration modules. Changed frozen inputs or
non-equivalent bodies fail before applying migration steps.

The origin revisions are not equivalent: the later Syncly constraint also admits
`agent_chat`. An alpha-175 upgrade must not temporarily exclude existing
`experiment` rows when applying the earlier Syncly origin revision. Use the
frozen combined constraint for that transition. A Syncly database already past
the combined revision must not narrow its constraint when encountering the
Honeycomb origin revision.

Undeclared compatibility metadata on the three immutable legacy revisions means
maintenance is required. The join also declares `backward_compatible = False`.
Downgrading through the join is refused: splitting the graphs would otherwise
drop schema still owned by the other parent. A recovery/promotion plan remains
separate from this unmerged PR.

## Historical common-file reconciliation

The two published baselines already differ in 300 same-path migration files.
293 differences only add `backward_compatible` metadata. The remaining seven
include documentation/error wording, lazy imports in 0131 and the intentional
model-default changes in 0161/0245; the later 0339 migration supplies the forward
default transition. Both original versions remain available in their retained
Git histories. This PR does not overwrite the Syncly files to hide the conflict.

The [individual review and resolution](shared-alpha-migration-review.md) accounts
for every difference. Both byte sequences are preserved in the package: active
canonical files and the checksum-bound historical archive. The updated release
checker retains the full raw diff and verifies original archives, required
baseline provenance and unchanged revision links. It permits no new migration
rewrites. Git commit ancestry is diagnostic only. The original checker report remains available as
the pre-reconciliation result; it is not suppressed or used to discard a baseline.
The historical review, checker update and both populated upgrade proofs must be
reviewed together before selecting or publishing a shared alpha.

Squash merges are supported. Preservation is established by the complete baseline
diff review, this feature matrix, real migration upgrades and consumer regression
checks. Save the reviewed/tested candidate's Git tree hash and compare the actual
squash result with the same hash through the checker's `--reviewed-tree` option.
Identical trees preserve all tracked contents and modes despite different commit
parents. A changed tree requires review and the affected tests again. Repository
merge settings remain unchanged; this does not authorize merging or publishing.

## Repeatable evidence

`scripts/manual/verify_shared_alpha_upgrade.py` requires an explicitly supplied
test server and a clean checkout of the frozen alpha-174 or alpha-175 source.
It creates and drops its own randomly named databases. It runs the real baseline
migrations, persists an agent, experiment conversation, completed evaluation,
question set/item and exact cap intent, then upgrades using the shared source.
The alpha-174 case also preserves an `agent_chat` conversation. The check compares
original values/relationships, repeats the upgrade and compares the final catalog
with a fresh shared database. Logs, original-record receipts and schema snapshots
are uploaded by the read-only shared-alpha CI workflow.

The general schema-autogenerate diagnostic currently errors on reflected
`Identity` defaults in this environment. Report that limitation separately;
catalog parity and record retention are distinct checks, not a claim that the
general metadata-drift tool passed.

Run the existing regressions associated with both histories, the focused restored
contracts, installed sample-wheel runtime checks and both current extension
compositions. Keep scripted provider evidence distinct from live LLM/browser QA.
No production tenant data or deployment is part of this verification.
