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
indirect tool and artifact consumers. Runtime scopes and signed policy remain limits: incomplete scopes fail rather
than silently widening access. Agent Lab accepts derived resource IDs only when the source agent is entitled to them.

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
| `python_execution_result` | Preview only. Grants no execution tools or authored-XML permission. |

Non-authored outputs remain excluded from model-authored XML parsing and `load_artifact_spec`. Extensions retain
ownership of their artifacts, dependencies, and new-agent recommendations; no tenant-specific producers are inferred.

## Regression evidence

The PostgreSQL standard-tool flow suite exercises tool-to-output/playbook composition, output-to-tool/playbook
selection, real spec and skill loading, removal, independently retained roots, admin restrictions, fresh catalog ownership checks for implicit resources, no persisted
implicit skills/artifacts, and unsaved Prompt Builder composition. Assignment-authority and KB lifecycle suites
cover transactional convergence and durable choices. Prompt preparation checks keep database work flat at one and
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
