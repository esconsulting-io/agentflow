# Automatic knowledge-base search

Agent settings include **Auto-recall KB documents**, stored as `automatic_kb_search`.
It defaults to **off** for existing and newly created agents. The setting controls
pre-turn retrieval in direct agent chats, including direct sub-agent chats. It does
not control the agent's KB assignments or ability to call retrieval tools.
The resolved automatic-recall catalog belongs to the executing agent; it does
not replace the run's KB selection. Delegated agents retain their own assignments
when the caller omits a KB selection, while explicit lists and `[]` still apply.

When enabled, chat preparation searches the agent's assigned, readable KBs before
execution and adds bounded snippets to user-turn context. An explicit
`knowledge_bases` request list narrows the scope; `[]` disables KB access for that
run. When disabled, preparation performs no automatic search and emits no KB
search progress status. Tool searches continue to use the existing assignment,
read-permission, and runtime-scope checks. Prompt previews honor the saved setting.

The setting is a strict boolean on agent and sub-agent settings APIs. Omission on
PATCH leaves it unchanged; explicit null, strings, and numbers are rejected.
Changing only this setting does not replace KB or tool assignments.

Apply migrations through `0261_merge_kb_retrieval_options` to every tenant before
deploying these readers, then deploy the frontend. This includes the default-off
switch (`0255_automatic_kb_search`) and saved search options (`0259_kb_retrieval_options`),
and joins their history with current main. Downgrading the column migrations loses
those saved preferences; the join itself changes no data. Rolling back application
code may restore its earlier automatic-search behavior.

Regression coverage protects:

- off suppresses retrieval and injected KB content while tool searches succeed;
- on resolves the assigned readable catalog without requiring a KB mention;
- per-run scope and explicit empty selections remain authoritative;
- direct sub-agent chats and prompt previews honor both toggle states;
- settings-only PATCHes persist both directions and preserve a real KB assignment;
- existing and new rows default off, and the database rejects null;
- frontend edit controls emit changes and save both directions without assignment updates.

Browser checks now include the real authenticated local SPA, real backend, and
real OpenAI GPT-5.4 calls against disposable PostgreSQL/Redis and a local S3 emulator.
Synthetic Harbor and Cedar documents were uploaded and indexed through the app.
No application endpoints or model responses were mocked. The earlier isolated
settings-row render remains supplementary evidence.

## Authenticated browser acceptance — October 13, 2026

The automatic-search feature passed the following observed scenarios. These are
local feature results, not a claim that all builder features or release gates pass.

| Scenario | Observed result |
| --- | --- |
| Existing main agent default | Off in read and edit views |
| Toggle with keyboard | Space changes the switch and saved state |
| Unsaved change, close, discard, reopen | Off retained |
| Save on, reload, reopen | On retained |
| Save off, reload, reopen | Off retained |
| Create a new sub-agent without opting in | Off, including post-create editing |
| Opt in during new-agent creation, then reload | On retained |
| Main/sub-agent independence | Main off while custom sub-agent on |
| Toggle with assigned KBs | KB assignments and required tools retained |
| Main off, unmentioned assigned KB | `list_knowledge_bases` and `retrieval` succeeded; correct Harbor phrase |
| Main on, unmentioned assigned KBs | Correct Cedar phrase with zero tool calls; latest user context contained retrieved snippets |
| Main on, explicit Harbor mention | Only Harbor snippets in latest user context; correct maintenance time with zero tools |
| Turn on to off in an existing chat | Next turn had no new KB snippets; tools obtained a different Cedar fact |
| Main off, explicit Cedar mention | Retrieval tool succeeded; correct maintenance time; no automatic snippets |
| Sub-agent on, no assigned KB | No automatic snippets or tools; answered UNKNOWN |
| Sub-agent on, Harbor assigned in builder | Correct escalation desk with automatic context and zero tools |
| Sub-agent off, Harbor still assigned | Retrieval tools succeeded; correct phrase; no automatic snippets |
| Main off, assigned KBs, tools forbidden by test prompt | No automatic snippets; answered UNKNOWN |
| Main on, question absent from KB content | Did not invent the missing Zenith code; answered UNKNOWN |

Evidence spans nine real conversations (one has two turns). Stored request
snapshots verify the latest user message independently of the model's explanation.
Turning off does not erase KB snippets from earlier turns already in conversation
history; it prevents new pre-turn retrieval. Fresh chats isolate that distinction.

- [Sanitized prompt/tool/answer evidence](qa/automatic-kb-search-2026-10-13/trace-evidence.json)
- [Builder off](qa/automatic-kb-search-2026-10-13/off-builder.jpg) and [builder on](qa/automatic-kb-search-2026-10-13/on-builder.jpg)
- [Automatic answer without tools](qa/automatic-kb-search-2026-10-13/on-chat.jpg)
- [Manual sub-agent retrieval while off](qa/automatic-kb-search-2026-10-13/off-subagent.jpg)

Two surrounding issues were observed in the initial pass and subsequently fixed
at the user's request (see the follow-up below):

- Existing-agent draft prompt preview shows `Agent draft: Extra inputs are not permitted`.
  The SPA sends `agent_draft`, while this backend's `SystemPromptPreviewRequest`
  forbids unknown fields and does not declare it. Both baseline source versions
  already contain that mismatch. Settings save/reload and actual chats succeed.
  This was the initial browser result; the repaired draft previews are now verified below.
- One successful manual retrieval response generated a malformed KB citation
  (`filename` instead of the required `file` attribute).
  The UI displayed `[invalid kb cite: missing file]`; the retrieved answer itself
  was correct. [Screenshot](qa/automatic-kb-search-2026-10-13/off-tool.jpg).
  The earlier report incorrectly called the long source ID malformed: the canonical
  locator wraps an opaque stored chunk ID that itself contains colons. The format
  is intentional and was preserved; both repaired citations resolve successfully.

Explicit empty request scope and authorization rejection are covered by the
automated suite; this browser pass does not claim those API-only cases, delegated
child execution, Agent Lab promotion, every model, or deployed-environment QA.
The temporary browser tab, frontend, API, worker, and disposable containers were
shut down after saving evidence. No shared tenant data or deployed environment
was changed, and no implementation changes were needed during this QA pass.

## Preview and citation follow-up

The local changes reuse the staged-preview implementation already under review
in [AgentFlow #1773](https://github.com/esconsulting-io/agentflow/pull/1773), including
commit `13de9fd43`, and the canonical `file` attribute fix present in
[KB #1819](https://github.com/esconsulting-io/agentflow/pull/1819) at
`19d761ce82377b22b0d67b9c7420b40090d39998`. Only the relevant fixes were applied;
the entire KB stack was not merged into this checkout.

- Strict `agent_draft` validation now accepts the editor definition and rejects
  malformed resource IDs. A separate Agent/SubAgent renders submitted resources,
  preferences, and prompt composition without changing the saved instance.
- Existing and prospective previews share the draft builder. Staged empty catalogs
  replace saved catalogs, and saved catalog builders are excluded from that preview
  path rather than queried and overwritten. Resource reads use existing bulk helpers;
  there is no per-resource query added by the preview fix.
- Citation instructions and automatic-context result tags now use the UI's exact
  `file` contract. The canonical chunk locator is unchanged. No streamed response
  rewriting or frontend compatibility aliases were added.

Verification against the real authenticated SPA, isolated infrastructure, and real
GPT-5.4 calls:

| Scenario | Result |
| --- | --- |
| Unsaved main-agent Instructions in direct/delegated preview | Pass |
| Unsaved existing sub-agent Instructions in delegated preview | Pass |
| Discard main-agent draft and reopen | Instructions empty again |
| Read persisted prompt blocks after both drafts | Zero rows contain either test marker |
| Automatic search off: model retrieves and emits citation | Correct answer, valid badge |
| Click manual citation | Correct original text displayed and highlighted |
| Automatic search on: model answers without tools and emits citation | Correct answer, valid badge |
| Click automatic citation | Same correct original text displayed and highlighted |
| Stored latest-user automatic context | `file` present, `filename` absent |

- 200 focused API/preview/context/citation tests passed in the final combined run.
- Ignoring `agent_draft`, accepting unknown draft fields, and reverting the context attribute to `filename` each
  failed the intended regression tests; restored tests passed.
- Scoped Pyright: zero errors, 19 existing warnings. Ruff and formatting passed.
- [Sanitized stored evidence](qa/automatic-kb-search-2026-10-13/followup-trace-evidence.json)
- [Main draft preview](qa/automatic-kb-search-2026-10-13/fixed-main-draft-preview.jpg)
  and [sub-agent draft preview](qa/automatic-kb-search-2026-10-13/fixed-subagent-draft-preview.jpg)
- [Manual citation](qa/automatic-kb-search-2026-10-13/fixed-manual-citation.jpg)
  and [opened source](qa/automatic-kb-search-2026-10-13/fixed-citation-document.jpg)
- [Automatic citation](qa/automatic-kb-search-2026-10-13/fixed-auto-citation.jpg)
  and [opened source](qa/automatic-kb-search-2026-10-13/fixed-auto-citation-document.jpg)

The local SPA had intermittent request/module-load failures while navigating;
reloads recovered them before successful retests. Those failures were not counted
as passing requests. The broader baseline suite limitations above remain; it was
not rerun for this bounded follow-up. The temporary browser tab and all QA services
were shut down after evidence was saved. No changes were committed, merged, or deployed.

### KB discovery decision and removal verification

The agent-callable `list_knowledge_bases` tool has been removed. The default prompt
composition now includes `available_knowledge_bases`, exposing only each authorized
KB's ID, name, and description. It does not include document lists, counts, tags,
timestamps, or file metadata. Existing guidance explains how to pass a retrieval
result's source to `read_kb_document`. Explicit custom prompt compositions remain
authoritative.

KB assignment now provides `retrieval` and `read_kb_document`. Automatic search
remains default-off and independent of these tools. Existing system-tool convergence
deactivates definitions removed from code and prunes their system-default assignments;
user-owned decisions and historical tool traces are preserved. Tool retirement needs
no additional schema migration; the automatic-search setting still needs migration 0255.

Authenticated Codex browser checks against disposable PostgreSQL, Redis, and S3:

- Main agent Config showed Automatic KB search **Off**, with two assigned KBs.
- Published prompt preview included both KB IDs, names, and descriptions only.
- A fresh catalog question returned both names/descriptions with zero tool calls.
- A fresh Harbor question called `retrieval` once with the Harbor ID and returned
  `cobalt-heron-47` with a rendered citation.
- A fresh Cedar question called `retrieval` once with the Cedar ID and returned
  `Silver Poppy` with a rendered citation. Opening it displayed the original document.
- Five recorded model requests included `retrieval`, excluded `list_knowledge_bases`,
  and contained no automatic `<retrieved_knowledge>` user-context block.

Evidence: [catalog answer](qa/automatic-kb-search-2026-10-13/removed-list-catalog.jpg),
[Harbor search](qa/automatic-kb-search-2026-10-13/removed-list-harbor-retrieval.jpg),
[Cedar search](qa/automatic-kb-search-2026-10-13/removed-list-cedar-retrieval.jpg),
and [request traces](qa/automatic-kb-search-2026-10-13/list-tool-removal-trace-evidence.json).
The first catalog request briefly displayed a stream-format error during local SPA
module hydration; the persisted answer loaded correctly. Subsequent fresh chats
completed normally. This transient navigation behavior is not counted as a passing
stream check.

Verification: 204 focused unit/API tests and seven real PostgreSQL capability
lifecycle tests passed. Ruff, formatting, diff checks, and generated fixture checks
passed. Scoped Pyright reported zero errors and six existing warnings. Removing the
default KB block or adding file metadata made the corresponding contract test fail;
both mutations were restored and the tests passed. Fixture regeneration also brought
existing misdirection generator fields into parity with its generated world.

Reconciled open KB PRs: [#1819](https://github.com/esconsulting-io/agentflow/pull/1819)
and its downstream [#1820](https://github.com/esconsulting-io/agentflow/pull/1820) and
[#1821](https://github.com/esconsulting-io/agentflow/pull/1821) now remove the newer
listing/file-inventory tool and replace its prompt instruction with retrieval-based
source discovery. The older retrieval PR [#1675](https://github.com/esconsulting-io/agentflow/pull/1675)
also removes the tool, its metadata/count helper, assignments and obsolete tests.
The earlier file-tool split #1683 already retires it, and #1793 changes the management
API's counts without reintroducing an agent-callable listing tool. Internal catalog
queries and management APIs remain available. Named-file browsing without a matching
retrieval passage is outside this selected agent interface.

The reconciliation passed 116 focused tests on the citation branch and on the
combined downstream branch, plus 137 focused tests on the older retrieval branch.
Lint and formatting passed. The post-main merge passed 111 scope, preview and retrieval tests. The final combined
KB-stack/backend integration passed 127 scope/preview/retrieval/catalog tests and
nine real PostgreSQL setting/capability lifecycle tests. A fresh disposable PostgreSQL
database upgraded successfully through both histories to the single shared head
`0258_merge_kb_automatic_search`; installed revision identities remain intact.
Ruff, formatting and the earlier lockfile check passed.
The frontend passed 78 final focused tests, policy/UI/lint checks, and typing against
its existing baseline. The changes are committed and pushed in backend #1829 and
frontend #3468; #1829 is based on the final KB branch (#1821) and also includes
#1827's skill-frontmatter migration dependency. Frontend hosted build, typing,
review and all eight unit-test shards passed. Hosted backend CI is
separate from these local checks. No PR was merged or deployed.

## Local verification

- 160 affected API, chat-context, and PostgreSQL tests passed.
- 149 focused scope, retrieval, and chat-preparation tests passed.
- 144 frontend settings tests passed; frontend typing passed its existing baseline.
- Ruff, formatting, migration-head, test-policy, UI-system, and changed-file frontend lint checks passed.
- Removing the automatic-search gate and removing the saved frontend field each made the intended regression tests fail; both mutations were restored and their tests passed.
- The full unit run passed 12,526 tests and failed the existing customer-neutrality check for `clients.xplor_contracts`. That failure also occurs on the unchanged source snapshot.
- Broader CI stopped on artifact-catalog and tenant-bootstrap fixture failures, reproduced on unchanged source; budget fixtures also rejected the test tenant prerequisite.
- A repository-wide Python type check was stopped after more than 20 minutes. Scoped Python checks completed with no errors and existing warnings.

A separate self-review checked defaults, strict updates, runtime gates, KB/tool
assignment preservation, scope authorization, progress, and persistence. No
independent agent review was performed. No changes were committed or deployed.


## Recall search settings (2026-10-13)

The three recall rows live in Response style and memory. Each uses the shared
settings toggle interaction used by Reflection and opens its search-settings
sidebar. Read-mode On/Off values open a read-only sidebar and share the same
button alignment as Response format and Reflection.

- Saved memories: result count (1–50) and minimum semantic similarity (nonnegative).
  Retrieval combines keyword and semantic relevance; the similarity floor applies
  to its semantic branch.
- Past conversations: conversation count (1–5) and included-text limit (500–12000).
  This is PostgreSQL keyword search.
- KB documents: result count (1–20), neighboring chunks on each side (0–10),
  conversation-aware query rewrite, expansion queries (1–5), and semantic,
  hybrid or keyword search. One query disables multi-query expansion. Query
  count includes the primary query; generated alternatives are bounded and
  deduplicated, so the actual count may be lower. Rewriting also retains the
  original wording as a fallback, for at most six distinct queries overall.

KB defaults live in `agents.kb_retrieval_options`, independent of personal-memory
privacy and `automatic_kb_search`. Migration `0259_kb_retrieval_options` adds this
non-null JSONB column with an empty-object server default. Existing rows hydrate
the defaults without backfilling document metadata. Apply it before code deployment.
Downgrade removes the stored KB search preferences. No indexes or additional
catalog queries are introduced.

Explicit per-run options override agent defaults, including false/zero values.
The existing `enable_query_expansion` override remains authoritative when query
count is omitted. Invalid types, bounds, enums, unknown preference keys and
contradictory query-count/expansion combinations are rejected. Prompt previews
use the staged memory and KB options without changing saved agents. Prompt
packing honors the configured result count and neighboring chunks.

Browser verification used the isolated local QA database: existing MainAgent and
new RecallOptionsQA preferences survived save/reload with all switches off;
all three sidebars opened; malformed numeric options were rejected; automatic
KB search returned the Cedar escalation label without tools; manual retrieval
with recall off returned its emergency phrase and a valid document citation.
Screenshots are recorded in the Codex task artifact folder. Hosted checks on the
latest PR revisions remain the merge gate.
