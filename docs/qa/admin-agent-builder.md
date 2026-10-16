# Admin agent builder regressions

The editor owns one draft until Save or Cancel. Moving among Instructions,
Tools, Skills, Artifacts, Knowledge Bases, Guardrails, and the full Prompt
Builder must preserve that draft. A catalog refresh must not restore a removed
selection. Creating an agent must persist its guardrails with its configuration.

## Resource contracts

Artifact declarations own their exact companion names. These capabilities are
bidirectional: choosing any member adds the complete capability; removing a
member removes its companions. The removal confirmation lists every affected
selection before applying the change. Artifact details show linked tools and
skills.

| Artifact | Companion tools | Companion skill |
| --- | --- | --- |
| `html_canvas` | `create_html_canvas` | `html-canvas` |
| `motion_html_canvas` | `create_motion_html_canvas` | `motion-html-canvas` |
| `podcast_episode` | `create_podcast_episode` | `podcast-production` |
| `model_council` | `model_council` | — |
| `model_election` | `model_election` | — |
| `draft_plan` | `planning`, `update_plan` | — |
| `draft_skill` | — | `skill-authoring` |
| `draft_tool` | — | `tool-authoring` |
| `draft_artifact_renderer` | — | `artifact-authoring` |

Shared loaders are requirements, not companions: artifacts need
`load_artifact_spec`; skills need `load_skill` and their declared tools;
knowledge bases need their catalogued retrieval tools. Removing one capability
must retain requirements still used by another. Hidden extension-owned
assignments and their requirements survive visible-catalog saves. Unchanged
system artifact assignments keep their ownership so bootstrap can converge them.

Missing or newly unavailable dependencies reject the complete edit. A saved
disabled assignment may remain, but it is omitted from the runtime prompt.
Globally disabled tools retain their catalog identity in the dependency graph,
so a saved capability can round-trip without a missing-producer error. Draft
previews validate those retained rows while registering only active tools.
No partial configuration or resource assignment should survive a failed settings
write. Prompt composition is published separately before settings; if the settings
write fails, the resource draft stays available for retry, but the composition
may already have been published.
Bulk additions retain those saved selections and add only currently available
resources. Both the Agents editor and Agent Lab use the same dependency resolver;
their previews submit staged selections before Save. Editor preparation requires
complete catalogs rather than substituting empty lists after failed reads.

## Authoritative automated coverage

- `test_agent_resource_dependencies.py` uses PostgreSQL to add and remove a
  capability through each entry point, retain a shared loader, reject a missing
  producer or guardrail atomically with configuration changes, and check that
  database round trips remain bounded.
- Assignment-authority, KB-lifecycle, and sub-agent handoff integration tests
  protect ownership, hidden assignments, and transaction rollback.
- `test_prompts_api.py` checks the rendered prompt for new and saved drafts,
  disabled resources, and clearing a populated resource snapshot without saving.
  Custom dynamic blocks receive the resolved resource IDs, including companions
  added by the dependency graph, matching the resource catalogs in that preview.
  Reintroducing the old truthiness check for an empty draft snapshot makes the
  clearing regression fail because removed skills reappear in the prompt.
- SPA editor tests protect navigation, catalog refresh, dependency removal,
  and guardrail creation. Prompt Builder tests protect preview invalidation and
  rendering XML catalogs as text, including wiki page entries.
- Main-agent and sub-agent save flows submit staged guardrails in the settings
  request. Rejected saves retain the complete draft for retry without refreshing
  assignments. Isolated mutations that omit guardrails, clear the draft before
  saving, or commit settings before validating resources fail these regressions.
- Agent Lab detail-flow tests hold a configuration response open to prove that
  resource reads start independently. They cover admin and non-admin requests,
  late admin access, and visible failures for each resource read. Failed reads
  must never become editable empty assignments.
- Agent Lab editor checks add the HTML capability from each member, preserve a
  saved disabled skill absent from read-only metadata, exercise bulk additions
  and removals, and inspect both the staged preview and saved assignment payload.
  These coordinator checks stub the details child; they prove the coordinator's
  contract, not the rendered selector/confirmation journey. Live browser proof
  remains required for that integration seam.

Mock-only assignment-order and requirement-expansion tests were removed in favor
of persisted outcomes. Passing mocked calls did not prove that a removed producer
became inactive or that a failed write left the agent unchanged.

## Live acceptance sequence

1. Create a sub-agent; add a guardrail and edit instructions. Navigate through
   every resource tab and open/close the full Prompt Builder. Verify the draft
   still contains every selection and edit.
2. Add an HTML capability from the artifact, skill, and producer-tool controls.
   Each entry point must show the same complete bundle. Remove a member and
   inspect the confirmation before accepting it.
3. Keep an independent skill while removing a bundle. Verify the shared loader
   remains. Repeat using bulk removal and refresh the catalogs.
4. Inspect skills, artifacts, a knowledge base, and wiki blocks in both the
   rendered inspector and full prompt. Unsaved selections must appear; removed
   selections must disappear. XML entries must remain visible as literal text.
5. Save, reopen, and reload. Verify resources, instructions, prompt composition,
   and guardrails against the saved draft. Capture screenshots of the populated
   preview and coordinated removal confirmation.

Use a disposable local tenant and normal authenticated admin login. Browser
evidence proves local behavior; hosted CI and deployment are separate checks.

## Request-efficiency contracts

The following counts concern the editor's resource/configuration reads; prompt
catalogs, guardrail catalogs, and list-page reads have separate purposes.

| Flow | Previous work | Required work |
| --- | --- | --- |
| Enter an existing editor | 9 HTTP reads in 3 stages | 7 reads in 2 stages; configuration owns selected resource IDs |
| Reopen resource/model selectors during one edit | 1 catalog request per opening | 0 additional requests after preflight; models share the pending request too |
| Existing Instructions count with a shared draft | Separate configuration GET | Use the draft's effective count |
| Non-admin page/agent selection | Admin LLM configuration and prompt reads that return 403 | Skip those reads; load when admin status becomes available |
| Non-admin resource details | Request disabled skills/unavailable artifacts with admin-only flags | Request only resources allowed by the user's permission |
| Agent Lab candidate details | 6 HTTP reads in 2 stages; failed resource reads become empty lists | 6 independent reads in 1 stage; any failure blocks incomplete editing |
| Preview an explicit draft | Reload saved prompt configuration and build saved resource catalogs | Use the submitted composition and staged resource catalogs |
| Preview without a sample message | Search assigned knowledge bases with an empty query | No knowledge retrieval |
| Serialize custom artifact catalog entries | Rediscover content roots for each unknown code declaration | Read the registry populated during startup; no discovery on reads |
| Save `G` changed guardrails with settings/resources | `G` independent HTTP writes and partial success | The existing configuration update includes the full guardrail selection; no additional guardrail request |
| Replace `G > 0` guardrail bindings | `G + 2` SQL statements | 3 statements: validation/locks, insertion, activation snapshot |
| Update `P > 0` tool approval overrides | `P` SQL updates | 1 set-based update; missing assignments roll back the transaction |

Each new editor session still refreshes its catalogs. The server validates edits
against current availability. A catalog failure blocks editor preparation instead
of treating stale or empty data as a successful refresh. Per-agent tool reads
remain because they carry assignment activity and approval overrides absent from
the global catalog. Skill support-file metadata and artifact agent bindings are
already read in batches; they do not issue a query per catalog entry.

Guardrail creation seeds selected bindings and durable default opt-outs in at
most two insert statements, inside the caller's transaction. Existing instance
IDs and customized policies remain unchanged. Catalog rows are locked in ID
order, and execution-plan caches are invalidated only after commit.

Regression checks exercise 1 versus 16 guardrails and 1 versus 25 custom
artifacts. Builder flow checks open every selector repeatedly and require a
constant request count. Temporary mutations in isolated checkouts verified that
reintroducing duplicate counts, non-admin reads, selector refetches, empty-query
retrieval, saved-resource reads, filesystem discovery, per-item guardrail/approval
SQL, serial candidate reads, or silent empty-resource fallbacks makes the relevant
checks fail. Local browser request tracing and screenshots remain a separate
acceptance gate.

Additional isolated mutations remove Agent Lab dependency resolution, omit its
staged preview, select resources from older assignment metadata, disconnect bulk
removal, or make bulk additions replace existing selections. The editor checks
fail on these mutations and pass after restoring production code.

Selected-block inspectors reuse the full composed preview, including its pending
request. Switching inspectors before the response arrives must not restart the
same request. An isolated mutation restoring the duplicate request fails the
pending-response regression. Agent Lab mounts the real Prompt Builder on the
same draft; disconnecting its open button or displaying inactive skill assignment
rows fails the corresponding flow tests. Stub-only layout and icon assertions
were removed because they could not detect a defect in the production UI.

## Authenticated local acceptance, 2026-10-06

The normal admin login was used on `localhost:8082` with the local AgentFlow API
on port 8000 and disposable PostgreSQL/Redis services. The existing SpendRight
preview on port 8080 remained running.

- Created `BuilderAcceptance20261006`, edited Instructions, added a guardrail and
  KB, navigated all resource tabs and the full Prompt Builder, then saved and
  reloaded: 45 tools, 10 skills, 11 artifacts, one KB and one guardrail persisted.
- Exercised HTML additions through artifact, skill and producer controls, bulk
  artifact removal/addition, and individual capability/KB removal. The final
  saved draft had 40 tools, eight skills, 12 artifacts, no KB and two guardrails.
  Removal dialogs identified affected resource kinds and names and named shared
  loaders that stayed assigned.
- Inspected populated skill, artifact, KB and wiki XML blocks and the composed
  delegated prompt. Removed HTML/Motion capabilities and the KB disappeared from
  the draft prompt while Instructions and retained resource blocks remained.
- Agent Lab opened the full builder, preserved staged changes on return, saved
  an HTML bundle and removed it through its skill. A fresh page reload showed
  zero skills, zero artifacts and 14 tools, matching the saved configuration.
- Browser tracing recorded 25 successful API responses during the Agent Lab
  flow. Reopening already assembled selected-block inspectors and the preview
  added zero preview calls. The resource/settings save used one PATCH, including
  both guardrails; it did not issue one write per guardrail.

Live reload exposed an additional persistence defect: exact snapshots protected
explicitly selected KB tools as though they were implicit system defaults. The
fix preserves only marked system-owned KB capabilities. The PostgreSQL lifecycle
regression removes explicit KB tools, commits, runs convergence and reloads the
runtime registry to prove they remain removed.

Review also found that a skill requiring `retrieval` independently of a KB could
lose that tool. Lifecycle coverage now assigns the skill before and after a KB,
detaches the KB, runs convergence and reloads the runtime registry. Independently
required tools remain active and lose the KB-owned marker when the last KB goes
away. KB grant availability/access validation remains at the existing mutation
and preview boundaries; the dependency graph does not duplicate those reads.

Screenshots and sanitized request evidence are in the local
`/tmp/admin-builder-browser-proof/` folder. This acceptance covers the builder
and prompt composition; it does not claim a hosted deployment or a live LLM
comparison run.

### Prompt disclosure readability

Generated skill/artifact/KB catalogs separate entries with blank lines and put
container tags on their own lines. Wiki directory and page sections use the same
spacing. The shared literal-XML viewer preserves line breaks in published,
staged, and individual-block previews while retaining Markdown headings and
lists. Source view retains the exact prompt, including indentation. No XML
parser, content normalization, new preview request, or dependency was added.

Core memory has one `user_memory` envelope with `user_core_memory` and
`agent_core_memory` children. Scope notices, remembered rows, and overflow
guidance are visually separated. Memory budgets, escaping, and scope policies
remain enforced. The previous multi-section registry test explicitly expected
duplicate `user_memory` wrappers; it was removed in favor of the actual memory
builder/registry test. Catalog tests parse escaped descriptions and preserve
canonical names, entry boundaries, and progressive disclosure: full skill
instructions and artifact teaching bodies do not enter summary catalogs.

The viewer regression mounts the real Markdown renderer instead of a text stub,
checks distinct literal artifact entries, and switches to exact Source view.
The regression checks actual line-break elements: DOM text alone cannot detect
the original whitespace collapse. Browser acceptance checks rendered boundaries.
Verify published and staged previews, inspect one block, and check both memory
scopes with scoped local fixtures. Soft-delete those fixture memories afterward.

Information clarity: 90/100 (A), with primary value/action 18/20 (A), scanability
22/25 (B+), copy economy 18/20 (A), consistency 14/15 (A), and disclosure 18/20
(A). High confidence for the inspected prompt previews. Long descriptions still
wrap naturally; Source and block inspection provide focused views. Preserve
rendered/source and composed-registry checks rather than adding mocked
viewer-prop or byte-for-byte whole-prompt snapshots.

Prompt boundary spacing uses one blank line after an opening block tag and one
before its closing tag. Core-memory scope sections follow the same rule; compact
catalog fields keep their adjacent lines. Skills, artifacts, wikis, and unwrapped
knowledge-base blocks use the existing shared wrapper rather than maintaining
separate outer-tag formatting. Already-authored wrapped content is preserved.
The catalog tests parse real output and protect symmetric boundary whitespace;
the composed memory test covers the nested scopes. Replacing the wrapper and
memory renderer with the preceding implementation fails all five focused
regressions. Broader preview, discovery, assembly, and cache checks cover the
shared-wrapper change (365 passing tests).

### Per-message preview regression

The builder displays only groups containing selected blocks. User-message blocks
belong to Per-message context regardless of caching scope; user blocks tagged
`reminder` belong to Reminders. Adding and removing the last block must show and
hide its group. Full published and draft previews render the API's complete
`messages` stack with role headings, rather than displaying only `system_prompt`.

Preview requests send the browser timezone, just as chat does. Direct previews
show it in the runtime-owned `current_user` block; delegated previews omit that
profile. A custom template can also use `client_timezone` in a per-message block.
Timezone is not a separately configured library row. An empty sample shows only
actual context and reminders, without invented user text or an empty user-message
entry. Explicit sample text is preserved. Returning to an unchanged preview
reuses its existing response.

ASGI regressions cover empty/explicit samples, prefix/message/reminder order,
absence of default retrieval and direct/delegated timezone behavior. Mounted SPA
flows cover complete rendered previews and populated-to-empty groups; request
contract tests cover timezone transmission. Restoring placeholder text or an empty
user-message entry, or removing timezone, message rendering or the group filter,
makes these regressions fail.
The unused helper tests for impossible circular JSON and clipboard formatting
were removed; actual preview rendering is the authoritative UI coverage.

### Required runtime blocks

The block catalog is an authoring catalog, not a claim that every runtime block emits content. Full preview now
lists required managed blocks only when their runtime builders emit them; optional selections remain editable even
when empty. The UI resolves this once on opening the builder and reuses the response across inspectors. Failed
resolution shows the existing retry alert; source typing does not send new preview requests.

Background controls require assigned children, a callable progress tool, and configured internal dispatch auth.
Saved-agent draft previews preserve the child's registered assignments. Core memory obeys the user's privacy switch
and the agent's `include_user_core` / `include_agent_core` policy. No stored facts means no runtime memory block.
The inspector displays the exact composed body, including distinct user and agent core-memory sections.

The API flow regression exercises saved/staged agents, missing children, disabled memory, disabled core policies,
and empty memories with real builders/assembly and a memory-store boundary fixture. Removing child preservation and
required-block filtering fails four cases. The mounted UI regression proves omitted blocks are absent, emitted
memory is readable without another call, and empty runtime groups disappear. A test-time filter mutation fails it;
these negative controls leave live sources unchanged. Focused final runs: 88 backend tests and 69 SPA tests passed.

## Saved changes in an existing conversation

Every new user turn must use the agent's current committed selections. It must
not require a reload, agent switch, or new conversation. A message already in
flight keeps its prepared context; Save affects the next message.

Full-selection saves preserve assignment ownership for retained artifacts;
unchanged defaults must not become user-owned merely because the editor submits
the whole selection. Single-resource removals use the same dependency transaction
as full saves. If a protected extension artifact still requires the resource,
removal returns 409 and rolls back the entire transaction. Persisted PostgreSQL
regressions cover both retained ownership and rejection without partial removal.

The authoritative regression layers are:

- PostgreSQL resource integration: two independently warmed prompt registries
  must reflect adding and removing skills, artifacts, and KBs after the shared
  post-commit invalidation, including saves that leave the tool set unchanged.
- Chat preparation: a user-created agent chatted with directly receives its own
  Instructions even when another agent owns a block with the same name. Prepared
  disclosures are injected once. Delegated children rebuild their own context.
- Provider transport: OpenAI and xAI follow-up user turns send the current prompt
  with the retained conversation history. A correct internal prompt snapshot is
  insufficient if continuation sends only the new user message. Pure tool-step
  continuations still reuse provider state. Sending full current history on each
  new user turn increases request payload size; it avoids inheriting obsolete
  instructions without adding a second prompt-state comparison or provider-specific
  instructions fallback.
- Request-scoped row reads: prompt rows and guardrail assignments are reused
  within one request, then read again on the next request on any worker. The old
  120-second prompt-row and 60-second guardrail caches could hide committed edits.
  Same-request post-commit invalidation remains for write-then-read flows. There is
  one tenant prompt-row SQL read per request and at most one guardrail assignment
  read per distinct agent in that request, rather than one per block or resolve.
- Draft preview: the Instructions preview uses the editor's shared draft while
  editing and the saved prompt while viewing. Changing a selection marks its
  preview stale without fetching on every edit. Explicit Refresh renders the
  latest prospective selections and reuses the draft's pending request.

The old TTL/LRU guardrail tests and malformed serialized prompt-cache recovery
checks were removed along with those caches. Existing row validation still
rejects malformed database state. Replacement tests fail against the original
cache implementations when the next request still sees a removed guardrail or
an enabled prompt block that another worker disabled. The provider regression
also fails against the old continuation path for both OpenAI and xAI.

For live acceptance, keep the same chat tab and agent selected throughout:

1. Record the initial catalog and callable tools in a QA conversation.
2. Save removal of skills/artifacts/tools, add a QA KB, and change Instructions.
   Inspect both the next response and the actual captured provider request.
3. Restore those resources, remove the KB and its exclusive tools, and repeat.
4. Disable and re-enable an optional prompt block. Confirm its actual prompt
   content disappears and returns on successive messages.
5. Set an agent-specific response-length guardrail, request a longer response,
   then remove it and repeat. Confirm enforcement changes on the next message.

Model self-reports can be mistaken and must be compared with actual provider
input and callable tools. Screenshots supplement that evidence; they do not
replace it. Local authenticated tests and isolated-worker tests are distinct
from a hosted deployment check. No chat polling or refresh endpoint is added.

A prompt revision conflict must also block subsequent agent Save attempts until
resolved. The editor must show the failed publication in Instructions, retain the
draft and settings edits, and keep the conflict visible when opening Prompt
Builder. Reload latest preserves edits on the new revision before retrying.
Previously the conflict suppressed the pending composition and the next Save
mistook that for a clean draft, persisted only resources and closed the editor.
The existing coordinator failure regression now exercises the second Save with
a structured 409 conflict, rather than merely asserting the first failed call.
