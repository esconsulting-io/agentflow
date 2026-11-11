# Agent resource dependencies

New agents independently preselect **Report only**, together with its required report-preparation playbook and
loaders. Planning and other optional output producers are not preselected. Selecting Planning explicitly includes
Plan and its playbook; removing Planning releases these unless another independent selection requires them. Existing
agents keep their saved artifact selections. This change does not migrate or remove user choices.

Tool, skill, and artifact selections are roots of one dependency graph. Artifact declarations own their required
tools/skills and which tools/skills include that output. Skill records continue to own editable tool requirements.
The graph is used for tool convergence, runtime catalogs, and read-only API metadata consumed by the SPA. Prompt
Builder composes an unsaved draft with the same runtime resolver without borrowing saved agent assignments.

Only independently selected skills/artifacts are persisted. Required tools retain managed provenance; echoing the
effective tool catalog in an editor save cannot promote them into independent choices. Cycles terminate, and removing
an owner releases its implicit resources while preserving other independent owners. Skill requirement edits reconcile
indirect tool and artifact consumers in the same transaction as the catalog edit. Runtime scopes and signed policy
remain limits. Explicit incomplete scopes fail before guardrails, memory compaction, or the main model call. Ordinary runs omit
unsupported producers and their unshared companions when a required resource is paused or deleted; explicitly
requesting those tools still fails. Passive saved resources whose prerequisites are filtered by a run gate are
omitted for that run; their saved selections remain intact. Active goal requirements remain mandatory. Agent Lab accepts derived resource IDs
only when the source agent is entitled to them.

## Bundled artifact audit

| Artifact | Required resources / inclusion |
| --- | --- |
| `report` | Report preparation skill and spec loader. Included by report preparation; the sole new-agent artifact default. |
| `draft_plan` | Planning skill, `planning`, `update_plan`. Included by Planning tool or skill. Tool-produced. |
| `html_canvas` | HTML canvas skill, its template companion, creator, skill and spec loaders. Included by creator or skill. |
| `motion_html_canvas` | Motion canvas skill, its template companion, creator, skill and spec loaders. Included by creator or skill. |
| `podcast_episode` | Podcast production skill and creator. Included by creator or skill. Tool-produced. |
| `model_council` | Model Council tool; selecting the tool includes its output. Tool-produced. |
| `model_election` | Model Election tool; selecting the tool includes its output. Tool-produced. |
| `draft_skill` | Skill authoring skill and loaders; included by its authoring skill. Admin-only. |
| `draft_tool` | Tool authoring skill and loaders; included by its authoring skill. Admin-only. |
| `draft_artifact_renderer` | Artifact authoring skill and loaders; included by its authoring skill. Admin-only. |
| `magazine` | Spec loader. Its HTML contract is self-contained; research and brand resources remain optional. |
| `draft_email` | Spec loader. Drafting grants no sending or mailbox permissions. |
| `warehouse_query_result` | Spec loader for its cached-reference presentation. Grants no database query tools. |
| `python_execution_result` | python_analysis; selecting the tool includes its output. Selecting the type grants no execution tool. Tool-produced. |

Non-authored outputs remain excluded from model-authored XML parsing and `load_artifact_spec`. Extensions retain
ownership of their artifacts, dependencies, and new-agent recommendations; no tenant-specific producers are inferred.

## Knowledge-base audit

KBs grant access to data, so reverse tool/skill dependencies do not select arbitrary KBs. New agents select no KBs;
neither `retrieval` nor `read_kb_document` is independently preselected in the bundled defaults. Tenant-authored
assignments and explicit tool choices remain durable.

| Selection or mode | Included resources / behavior |
| --- | --- |
| Assigned KB | Managed `retrieval` and `read_kb_document` tools. No mandatory skill or artifact. |
| Explicit `retrieval` tool, or a skill requiring it | Includes `read_kb_document`; selects no KB and grants no additional data access. |
| Last KB removed | Releases KB-owned tools; preserves independent tool/skill owners and their required reader. Earlier opt-outs are restored. |
| Run KB scope omitted | Uses the agent's authorized assigned KBs. |
| Run KB scope `[]` | Disables both model-callable KB tools for this run; saved assignments remain unchanged. |
| `tool_calls` / `both` mode | Exposes the search/reader pair when available in the selected catalog. |
| `automatic` mode | Keeps automatic context retrieval; excludes the model-callable search/reader pair from both required run grants and exposed tools. |

The bundled KB manifest is an excluded `_template` recipe, not a concrete default KB. No bundled core skill declares
a particular KB requirement. Report preparation and extension email-drafting guidance describe KB research as
conditional evidence gathering, so they do not grant KB access or require every agent to search one. Generic KB
search returns evidence and citations rather than requiring an output artifact. File, Office, PDF, and website KB
sources use the same search/reader capabilities; attachment tools retain their separate always-included policy.

Code-managed KB manifests retain their explicit per-agent initial defaults; tenant-owned KBs remain selected by
authorized assignments. Pausing a KB retains its saved assignment but releases its implicit tools; re-enabling it
restores them. Independent tool choices and other resource owners survive either transition. Source indexing health
is separate from availability and does not change saved capability ownership. Signed runtime scope still limits
reads. This audit adds no name/tag inference, no customer KB in core, and no schema migration.

Regression coverage exercises assigned KBs in all three retrieval modes (inherited settings and explicit overrides),
explicit empty run scopes, shared reader
ownership, independent search choices, last-KB removal, new-agent defaults, and unchanged durable registrations.
The automatic-mode regression fails before the fix because attachment required the reader after automatic-mode
filtering hid it. Runtime resolution adds no database reads; dependency convergence remains one set-based graph.

## Catalog lifecycle and concurrency

Pausing a skill or artifact retains the independent selection without deriving tools from it. Pickers and new-agent
recommendations exclude paused resources and unavailable prerequisite closures. A new selection requiring a paused or missing resource is rejected. Existing unsupported selections remain
durable and inert until their dependencies return. Removing or deleting a resource releases its implicit tools; artifact restoration and skill imports
reconcile consumers too. Shared and explicit tool owners remain intact throughout these changes.

Skill requirement edits, availability changes, archive/restore, and deletion converge all affected agents atomically.
A missing required tool rolls back the metadata, files, revision, and grants together. Metadata dependency writers
serialize before locking resource rows; ordinary assignments use compatible shared resource locks and stay parallel.
Skill and artifact writers first hold the ownership activation guard, so operator deactivation waits for queued
metadata edits and denied writes do not acquire the dependency mutex.
The locks cover transitive producer and playbook dependencies before agent assignment locks. Consumer reconciliation
uses bulk queries rather than one transaction per agent. It includes inactive resource owners so reactivation cannot
restore stale grants; tenant-wide default scans still target active agents only. KB deletion locks its owners before
changing junctions, preventing a deletion/unassignment lock cycle. Admin assignment reads can include unavailable KB metadata without
expanding ordinary reads or signed runtime scopes.
Assigned-skill admin metadata uses `include_unavailable=true` to retain unavailable skills while excluding
removed agent assignments. The separate `include_disabled` option explicitly includes disabled assignment rows.

Partial edits leave omitted tool selections untouched and converge requirements after the new resource roots are
written. They do not reconstruct and rewrite a preserved tool snapshot after taking agent locks. The settings tool
returns and audits effective committed tool IDs, including required companions. A resource deleted after the request
preread produces HTTP 422 without persisting scalar or assignment changes.

An authorized selection already in flight when a resource is paused may retain that paused resource as durable user
intent. It provides no implicit capability until re-enabled. Missing or deleted resource identities are rejected.

## Regression evidence

The PostgreSQL standard-tool flow suite exercises tool-to-output/playbook composition, output-to-tool/playbook
selection, real spec and skill loading, removal, independently retained roots, admin restrictions, fresh catalog ownership checks for implicit resources, no persisted
implicit skills/artifacts, and unsaved Prompt Builder composition. Assignment-authority and KB lifecycle suites
cover transactional convergence, pause/re-enable, archive/restore, deletion, imports, metadata rollback, and concurrent
assignment versus pause/delete without stale tool grants. Prompt preparation checks keep database work flat at one and
50 resources: nine cold checkouts / 19 statements, two warm checkouts/statements, peak four connections.

SPA editor and Agent Lab tests cover linked selection, preview/save payloads with independent roots, shared
requirements, removal previews, and tool-produced output boundaries. Real app verification uses the disposable local
tenant and normal authentication, including a new agent, saved artifact selections, and actual model execution.

Chat admission adds one bulk tool-catalog read for ephemeral run requirements, independent of the number of
resources or tools. It reads active tenant policy freshly rather than caching authorization; dispatch rechecks
the pinned tool fingerprints under the assignment locks. The measured chat workload completes all turns with
50 checkouts per turn (the preceding budget was 49); the checked-in load budget includes that one read.

No schema migration is required. Rollback restores the preceding dependency declarations and resolver; no derived
skill/artifact grants need cleanup. Tool requirements converge on the next resource write or tenant bootstrap.
