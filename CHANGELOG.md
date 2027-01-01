# Changelog

All notable changes to AgentFlow Core are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/)
with PEP 440 pre-release suffixes (`0.3.0a1`).

## Unreleased

Core moved to a repository with a clean history under the same name, `esconsulting-io/agentflow`. Releases up to
`0.18.0rc2`, their pull requests and the links in the sections below are in the archived
`esconsulting-io/agentflow-legacy`; numbering continues above them (`release-history/legacy-releases.json`).

The first public release. It contains:

- The FastAPI runtime: agents and sub-agents, tool dispatch with approvals, SSE streaming with stream recovery and
  cooperative cancellation, and the persistence outbox.
- Database-per-tenant PostgreSQL with pgvector, Alembic migrations, and tenant catalog convergence.
- Knowledge bases with retrieval, skills, prompt blocks, artifact types, mentions, and memory.
- The extension contract (`AgentFlowExtension`, loaded from `AGENTFLOW_EXTENSION_MODULES`) and a runnable example in
  `examples/hello_extension/`.
- Budget admission, usage accounting, and code-owned model pricing.

### Changed

- Slack slash commands reach the agent as the full text the user typed, including the command name (for example
  `/record https://example.com/meeting`), so one bot can serve several commands. A command typed without arguments
  now runs with the command name as its message.

### Fixed

- Automatic Slack app creation refuses a bot scope that an app manifest cannot request, such as the classic `read`
  scope, before calling Slack, and names it. When Slack rejects a manifest with `invalid_manifest`, the error now
  includes Slack's own reasons (field and message). A bot with `im:history` gets the App Home Messages tab, so people
  can DM it and reply to its DMs.

## [0.34.0rc1] - 2027-01-01

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.31.0.dev5`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.32.0.dev1`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.32.0`: applies migrations declared not backward compatible: `0521_execute_code`.

<!-- Release notes generated using configuration in .github/release.yml at v0.34.0rc1 -->

### What's Changed
#### Other changes
* Prioritize active Python requests over sandbox refill by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/135
* Release 0.33.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/134


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.33.0rc1...v0.34.0rc1

## [0.33.0rc1] - 2026-12-31

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.31.0.dev4`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.31.0.dev5`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.32.0.dev1`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.32.0rc2`: applies migrations declared not backward compatible: `0521_execute_code`.
>
> - From `0.32.0`: applies migrations declared not backward compatible: `0521_execute_code`.

<!-- Release notes generated using configuration in .github/release.yml at v0.33.0rc1 -->

### What's Changed
#### Other changes
* Rehearse stable cuts only from versions older than the candidate by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/122
* Show baseline, candidate and change in the evaluation chat artifact by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/124
* Run Python and JavaScript through execute_code in disposable SugarBun workers by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/127
* Release 0.32.0rc2 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/123
* Evaluate saved and draft agents, compare settings and create from a candidate by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/128
* Show inherited reasoning in chat and stabilize evaluation drilldown by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/130
* Prewarm single-use Python sandboxes and report execution timings by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/129
* Release 0.31.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/131
* Release 0.32.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/133


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.32.0...v0.33.0rc1

## [0.32.0] - 2026-12-31

<!-- Release notes generated using configuration in .github/release.yml at v0.32.0 -->

### What's Changed
#### Other changes
* Release 0.31.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/117
* Hide unavailable models in web pickers and keep saved choices identifiable by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/118
* Preserve model picker validation when reopening agent settings by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/119
* Attach optional holdouts to evaluation question sets by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/120


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.31.0...v0.32.0

## [0.31.0] - 2026-12-31

<!-- Release notes generated using configuration in .github/release.yml at v0.31.0 -->

### What's Changed
#### Other changes
* Adopt Acorn 0.87.154 and verify the composer stays white on focus by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/99
* Make evaluation startup, retries and agent creation consistent by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/101
* Release 0.30.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/100
* Stream temporary history compaction progress during chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/102
* Adopt Acorn 0.87.175 for inline compaction and summary controls by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/103
* Keep evaluation reviews connected and confirm the selected setup by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/104
* Keep workspace controls accessible after the Acorn 0.87.175 upgrade by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/105
* Support embedded report exports, grouped record reviews and inline trends by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/107
* Adopt Acorn 0.87.183 and Bugspray 0.5.11 for artifact readers and inline sources by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/110
* Adopt Acorn 0.87.184 and Bugspray 0.5.12 and restore web reader checks by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/111
* Embed AgentFlow workspace and chat in vanilla JS, React and Vue by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/112
* Run workspace browser parity on manual release dispatches by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/113
* Release 0.30.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/114
* Complete blind review and independent judge validation in Evaluations by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/115
* Restore configuration labels in evaluation result tables and chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/116


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.30.0...v0.31.0

## [0.32.0rc2] - 2026-12-30

<!-- Release notes generated using configuration in .github/release.yml at v0.32.0rc2 -->

### What's Changed
#### Other changes
* Rehearse stable cuts only from versions older than the candidate by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/122


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.32.0rc1...v0.32.0rc2

## [0.31.0rc1] - 2026-12-30

<!-- Release notes generated using configuration in .github/release.yml at v0.31.0rc1 -->

### What's Changed
#### Other changes
* Adopt Acorn 0.87.154 and verify the composer stays white on focus by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/99
* Make evaluation startup, retries and agent creation consistent by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/101
* Release 0.30.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/100
* Stream temporary history compaction progress during chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/102
* Adopt Acorn 0.87.175 for inline compaction and summary controls by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/103
* Keep evaluation reviews connected and confirm the selected setup by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/104
* Keep workspace controls accessible after the Acorn 0.87.175 upgrade by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/105
* Support embedded report exports, grouped record reviews and inline trends by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/107
* Adopt Acorn 0.87.183 and Bugspray 0.5.11 for artifact readers and inline sources by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/110
* Adopt Acorn 0.87.184 and Bugspray 0.5.12 and restore web reader checks by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/111
* Embed AgentFlow workspace and chat in vanilla JS, React and Vue by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/112
* Run workspace browser parity on manual release dispatches by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/113
* Release 0.30.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/114
* Complete blind review and independent judge validation in Evaluations by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/115
* Restore configuration labels in evaluation result tables and chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/116


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.30.0...v0.31.0rc1

## [0.30.0] - 2026-12-29

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`, `0519_assignment_approval`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.30.0 -->

### What's Changed
#### Other changes
* Complete the evaluation workflow from comparison to a new agent in Chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/92
* Keep Record List scrollable with edge fades and adopt Bugspray 0.5.10 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/93
* Adopt Acorn 0.87.153 for shared artifact readers and keyboard focus by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/94
* Fix Record List scroll fades and verify Acorn 0.87.153 chat and keyboard behavior by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/95
* Verify chat questions stay attached to the composer by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/96
* Verify the 500 ms clipped-text hover delay in the Agents table by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/97


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.30.0.dev4...v0.30.0

## [0.30.0rc1] - 2026-12-28

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`, `0519_assignment_approval`; leaves fewer rows in `agent_tools`.
>
> - From `0.29.0.dev1`: applies migrations declared not backward compatible: `0519_assignment_approval`.
>
> - From `0.29.0rc1`: applies migrations declared not backward compatible: `0519_assignment_approval`.

<!-- Release notes generated using configuration in .github/release.yml at v0.30.0rc1 -->

### What's Changed
#### Other changes
* Reject classic Slack bot scopes before provisioning and surface manifest validation errors by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/85
* Unify artifact presentation, editing and assignment approvals with Acorn 0.87.151 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/84
* Align web browser checks with Acorn 0.87.151 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/86
* Release 0.29.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/83
* Keep unavailable runtime prompt blocks out of saved configurations by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/87
* Correct obsolete chart tags before they reach chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/88
* Preserve source observations when authoring and correcting chart rows by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/89
* Adopt Bugspray UI review 0.5.9 so the short-host probe shortens the window itself by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/90
* Validate attributed news stories and mixed quiz question types by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/91
* Complete the evaluation workflow from comparison to a new agent in Chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/92
* Keep Record List scrollable with edge fades and adopt Bugspray 0.5.10 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/93
* Adopt Acorn 0.87.153 for shared artifact readers and keyboard focus by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/94
* Fix Record List scroll fades and verify Acorn 0.87.153 chat and keyboard behavior by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/95
* Verify chat questions stay attached to the composer by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/96
* Verify the 500 ms clipped-text hover delay in the Agents table by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/97

### New Contributors
* @AndySwansburg made their first contribution in https://github.com/esconsulting-io/agentflow/pull/90

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.29.0rc1...v0.30.0rc1

## [0.29.0rc1] - 2026-12-27

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.29.0rc1 -->

### What's Changed
#### Other changes
* Release 0.28.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/80
* Show matched eval scores in chat and retain accepted stream failure reasons by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/81
* Deliver completed Slack replies to bound peers with thread-scoped chat access by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/82


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.28.0rc1...v0.29.0rc1

## [0.28.0rc1] - 2026-12-27

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.28.0rc1 -->

### What's Changed
#### Other changes
* Use workspace models and scoped chat links for evaluation reviews by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/67
* Keep judge selection accessible during preflight by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/69
* Remove the redundant chunk count from the KB content header by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/70
* [ES-1051] Block customer names in Core and drop the old release secret names by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/71
* [ES-1280] Name wiki version authors and link run authors to their conversation by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/72
* Use scoped Core batch jobs for KB creation activity by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/73
* Keep eval comparisons on matched scores and surface uncertain judge charges by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/74
* Release 0.27.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/65
* Use the evaluation comparison for matched results and show partial spend by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/75
* Keep the budget visible before evaluation work starts by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/76
* Let Slack agents respond to peers in shared threads without looping by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/77
* [ES-1281] Let extensions open Slack modals from a button and handle their submissions inline by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/78
* Keep generated claims separate from matched evaluation results by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/79


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.27.0rc2...v0.28.0rc1

## [0.27.0rc1] - 2026-12-26

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.27.0rc1 -->

### What's Changed
#### Other changes
* Release 0.26.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/60
* Allow in-flight replies to finish during worker replacement by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/61
* Release 0.26.0rc2 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/62
* Simplify evaluation review and fix holdout scores on mobile and desktop by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/63


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.26.0rc2...v0.27.0rc1

## [0.26.0rc2] - 2026-12-26

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.26.0rc2 -->

### What's Changed
#### Other changes
* Read Slack channel history with the bound workspace bot by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/58
* Draft knowledge base settings from opt-in metered previews by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/59


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.26.0rc1...v0.26.0rc2

## [0.26.0rc1] - 2026-12-26

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.26.0rc1 -->

### What's Changed
#### Other changes
* [ES-1274] register_agent_team_wiki adds the available_team_wiki prompt block to that agent's defaults by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/52
* Release 0.25.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/53
* Show the original PDF upload filename in KB search and content by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/54
* Wait for transient eval budget holds and flag incomplete runs by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/55
* Route Reindex to stored files for uploaded knowledge bases by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/56
* Import Slack parent attachments on addressed thread replies by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/57


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.25.0rc1...v0.26.0rc1

## [0.25.0rc1] - 2026-12-26

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.25.0rc1 -->

### What's Changed
#### Other changes
* Protect unsaved knowledge base drafts and validate chunk settings by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/34
* Confirm discard before continuing KB scope and access tests by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/35
* Retry PDF vision loading without losing the knowledge base draft by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/37
* Adopt Bugspray UI review 0.5.8 for short drawer radio hit testing by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/38
* Unify evaluation reviews and judge calibration with budgeted improvement runs by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/39
* Show KB model providers once and align Group and Visibility in the creation drawer by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/40
* Keep evaluation configuration actions available on tied results by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/41
* Release 0.24.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/36
* Give evaluation chart hover targets room on both sides by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/42
* ES-1237 Move Hello and Northwind to setup(af) and test both examples in CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/43
* Show the slash command name to the agent (ES-1254) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/44
* Teach extension API v2 and reject legacy imports in guides and examples (ES-1236, ES-1238, ES-1239) by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/46
* ES-1240 Add agentflow extension new with optional content and a scaffold check by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/47
* ES-1242 Generate examples/hello_extension from the extension scaffold by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/49
* ES-1244 Publish the extension reference under guides/extensions by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/50
* [ES-1255] Shared tenant team wiki with full-text search and longer history by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/48


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.24.0rc1...v0.25.0rc1

## [0.24.0rc1] - 2026-12-26

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.
>
> - From `0.22.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`.

<!-- Release notes generated using configuration in .github/release.yml at v0.24.0rc1 -->

### What's Changed
#### Other changes
* [ES-1234] Stop root-turn renewal on an event so a swallowed cancel cannot hang the turn exit by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/29
* [ES-1235] Declare budget preparation funder headers and errors in the SDKs by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/28
* Release 0.23.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/30
* Set the workspace PDF vision model and preview Automatic in Acorn by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/27
* Let agents decide when to reply in every chat by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/31
* Check the response settings label on partial saves by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/32
* Make PDF vision opt-in and preselect the workspace model by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/33


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.23.0rc1...v0.24.0rc1

## [0.23.0rc1] - 2026-12-25

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`; leaves fewer rows in `agent_tools`.
>
> - From `0.20.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`.
>
> - From `0.20.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`.
>
> - From `0.22.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`, `0517_pdf_vision_default`.

<!-- Release notes generated using configuration in .github/release.yml at v0.23.0rc1 -->

### What's Changed
#### Other changes
* Release 0.22.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/14
* Block web-dev releases incompatible with the live Agents API by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/15
* Adopt Acorn 0.87.149 for the web theme, tool decisions and feedback by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/16
* Default related charts to a carousel and bundle read-only artifact views by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/17
* Adopt Acorn 0.87.150 for chat events, charts and artifact actions by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/19
* Exercise the waterfall preview through its View data button by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/20
* [ES-1224] Move Core Python and bundled content under agentflow_core by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/21
* [ES-1224] Read packaged artifact views from their new folder in the web snapshot test by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/23
* [ES-1225] Reject old import names in Core code and tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/22
* Keep knowledge base filenames readable at 320px by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/24
* Support named local tenants and present recommendations in Acorn by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/25
* Add a workspace PDF vision default and expose Automatic resolution by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/26


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.22.0rc1...v0.23.0rc1

## [0.22.0rc1] - 2026-12-24

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`; leaves fewer rows in `agent_tools`.
>
> - From `0.19.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.
>
> - From `0.19.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.
>
> - From `0.20.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.
>
> - From `0.20.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.
>
> - From `0.21.0rc1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.
>
> - From `0.22.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0516_agent_search_schema`.

<!-- Release notes generated using configuration in .github/release.yml at v0.22.0rc1 -->

### What's Changed
#### Other changes
* Release 0.21.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/9
* Use explicit knowledge tools and enforce isolated evaluation policies by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/8
* chore(ci): use all 8 cores for pyright, move remaining ubuntu-latest jobs to ubicloud, gate macOS/Win CLI off PRs, set artifact retention by @chafreaky in https://github.com/esconsulting-io/agentflow/pull/11
* Align agent storage with the tool-directed knowledge contract by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/10
* Send private or public knowledge base visibility from Acorn by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/6
* Verify supported KB visibility options and reset sharing on cancel by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/13

### New Contributors
* @chafreaky made their first contribution in https://github.com/esconsulting-io/agentflow/pull/11

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.21.0rc1...v0.22.0rc1

## [0.21.0rc1] - 2026-12-24

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.21.0rc1 -->

### What's Changed
#### Other changes
* Offer optional PDF vision when creating a knowledge base in Acorn by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/3
* Release 0.20.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/4
* Honor knowledge base visibility and default new file and website imports to private by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/5
* Check private search denial alongside public catalog availability by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/7

### New Contributors
* @agentflow-release[bot] made their first contribution in https://github.com/esconsulting-io/agentflow/pull/4

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.20.0rc1...v0.21.0rc1

## [0.20.0rc1] - 2026-12-24

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.20.0rc1 -->



**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.20.0.dev3...v0.20.0rc1

## [0.19.0rc2] - 2026-12-24

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.19.0rc2 -->

### What's Changed
#### Other changes
* Separate the Model performance marker key from the candidate list by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/15
* Keep evaluation results steady when opening candidate details by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/16
* Adopt Acorn UI 0.87.129 and clarify plain Markdown skill uploads by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/13
* Update browser tests for Acorn 0.87.129 and Core SDK 3.0.0-rc.4165 by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/17
* Show standalone KB creation status when file counts are null by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/18
* Keep AgentFlow split panels steady with shared Acorn 0.87.142 by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/19
* Show only the clipped title or description on hover and focus by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/22
* Cover saved chat search beyond the first page in Acorn 0.87.142 by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/21
* Give mock web searches real citation handles and clarify scorecard criteria by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/23
* Use an available embedding for new KBs and verify current index details by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/25
* Judge required work against tool results and flag unsupported passes by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/24


**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.19.0rc1...v0.19.0rc2

## [0.19.0rc1] - 2026-12-23

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.19.0rc1 -->

### What's Changed
#### Other changes
* Release 0.18.0rc3 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow/pull/3
* Sync Bugspray's UI review helpers to 0.5.7 by @AndySwansburg in https://github.com/esconsulting-io/agentflow/pull/12
* Settle KB embeddings with the exact model identity returned by OpenRouter by @jswansburg in https://github.com/esconsulting-io/agentflow/pull/11

### New Contributors
* @agentflow-release[bot] made their first contribution in https://github.com/esconsulting-io/agentflow/pull/3

**Full Changelog**: https://github.com/esconsulting-io/agentflow/compare/v0.18.0rc4...v0.19.0rc1

## [0.18.0rc3] - 2026-12-23

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.18.0rc3 -->

### What's Changed
#### Other changes
* [ES-1233] Point the legacy release ledger at the rewritten main by @Ghvstcode in https://github.com/esconsulting-io/agentflow/pull/2

### New Contributors
* @Ghvstcode made their first contribution in https://github.com/esconsulting-io/agentflow/pull/2

**Full Changelog**: https://github.com/esconsulting-io/agentflow/commits/v0.18.0rc3

## [0.17.0rc1] - 2026-12-21

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.15.0`: leaves fewer rows in `agent_tools`.
>
> - From `0.16.0rc1`: leaves fewer rows in `agent_tools`.

<!-- Release notes generated using configuration in .github/release.yml at v0.17.0rc1 -->

### What's Changed
#### Other changes
* Release 0.16.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3613
* docs(docs-site): replace openapi.json symlink with make sdk-schema synced copy by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3610
* Release 0.15.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3614
* [ES-1130] Unblock extension auth hooks and local development ergonomics by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3615
* Render assigned artifacts inline and unify resource authoring by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3616
* [ES-1146] Exclude web/ from Docker, Python packaging, pre-commit and gitleaks; add CODEOWNERS by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3617
* [ES-1138] Keep heavyweight SDKs out of core startup imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3618
* docs(docs-site): collapse duplicate ES Consulting footer links by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3623
* [ES-1145] Exclude web/ from Core CI and sync ci/checks.toml by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3622
* [ES-1140] Add opt-in SAVEPOINT rollback isolation for integration tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3619
* [ES-1142] Remove unit PDF/CORS hotspots and re-tier pure-logic integration tests to unit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3620
* [ES-1139] Run mutation suites on parallel workers from a fork server by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3621
* [ES-1141] Seed KB and attachment test worlds once per module by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3624
* [ES-1143] Make test logins cheap with one SCRAM iteration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3627
* [ES-1143] Fix event-loop freezes, the stack port clash and lease-test timing by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3626
* [ES-1143] Make the unscheduled metrics coroutine test able to fail by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3628
* [ES-1132] Remove Auth0 defaults from the TypeScript SDK, CLI, and eval runner by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3625
* [ES-1162] Stop a leftover tenant registry reaper from failing a test worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3631
* [ES-1148] Import agentflow-standalone-app into web/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3630
* [ES-1143] Collect garbage less often in mutation suites by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3632
* [ES-1143] Add a local preflight for every check except integration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3629
* [ES-1151] Add web CI, nightly tests and web-dev deployment by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3633
* [ES-1151] Keep the browser test server's idle connections open by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3636
* [ES-1164] Upgrade web/ to Vite 8.3.7 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3638
* [ES-1153] Remove the SheetJS CDN tarball from web/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3639
* [ES-1157] Add a portable container image for the web app by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3641
* [ES-1152] Add make up to run the API and web app together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3640
* [ES-1157] Check the published web image for the package token before pushing it by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3643
* [ES-1131] Add built-in generic OIDC / JWKS authentication and deprecate AUTH0_* settings by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3637
* [ES-1154] Remove customer branding and deployment values from web/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3642
* [ES-1165] Keep Edit tool in place while the module lookup finishes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3644
* Retry the web-dev configuration check until the new version is served by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3646
* [ES-1158] Run fixed and token web sites on Core without the standalone extension by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3645
* [ES-1167] Print the page state when a browser test fails by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3648
* [ES-1168] Name agents in Explorer from Core's agent list by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3649
* [ES-1170] Move the web app's planning history out of the repo by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3655
* [ES-1171] Split hosted integration tests across four machines by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3650
* [ES-1172] Resolve the caller's catalog scope once per selection by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3653
* [ES-1172] Accept complete shards when main collects no coverage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3660
* [ES-1172] Import ddtrace only when Datadog is switched on by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3654
* [ES-1172] Reuse the compiled SugarBun wheel in pull request quickstart runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3652
* [ES-1172] Cancel preflight when the signal arrives as it starts waiting by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3664
* [ES-1172] Run affected tests in warm containers with one command by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3658
* [ES-1172] Bound the SQL statements of a chat turn by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3666
* [ES-1172] Fork test children from a process that has finished its imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3656
* [ES-1172] Start tests without the wheel job and report coverage outside the test check by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3661
* [ES-1172] Let simultaneous retries of one Slack link both succeed by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3665
* [ES-1159] Sign in to the web app through any OpenID Connect provider by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3647
* [ES-1172] Report a local test session that stops early by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3667
* [ES-1172] Keep burst database connections open in test processes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3657
* [ES-1172] Prove chart rules without a chat turn and remove idle waits from turn tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3668
* [ES-1172] Calculate spreadsheets on machines with 16 or more cores by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3671
* [ES-1172] Make the lint check faster by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3669
* [ES-1172] Fork the crash and restart tests' children and start deadlines when they are ready by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3672
* [ES-1172] Compile the test modules once, before the xdist workers start by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3675
* [ES-1172] Run unit tests on 16 cores by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3670
* [ES-1172] Stop sending unchanged skill files to PostgreSQL on every tenant bootstrap by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3674
* [ES-1172] Skip symlink resolution for artifact files whose path already matches by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3678
* [ES-1172] Import the application with a quarter less CPU by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3676
* [ES-1187] Finish a yielding turn's saves before its run settles by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3680
* [ES-1172] Converge system agents in one transaction with a fixed number of queries by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3677
* [ES-1172] Share the fork servers' preload and interpreter reset by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3679
* [ES-1172] Pick local tests from a recorded map by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3681
* [ES-1172] Share one evaluated agent across the eval improver's read and refusal checks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3673
* [ES-1161] Test the web container in a browser against bare Core by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3685
* [ES-1172] Only download a test map made on this repository's own main by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3684
* [ES-1172] Keep test modules that share fixtures on one worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3682
* [ES-1172] Give turn tests a copy of one bootstrapped catalog instead of bootstrapping each by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3683
* [ES-1172] Roll back the migration that the MCP freshness test replays by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3688
* [ES-1172] Reuse local test databases by what their builds actually read by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3687
* [ES-1172] Roll back the migrations that the Agent Lab origin test replays by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3691
* [ES-1172] Prove the Python sandbox's limits in 11 Pyodide loads instead of 21 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3692
* [ES-1172] Compare forecasts across thread counts with one seasonal fit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3693
* [ES-1172] Make the tests that read the whole source tree fast by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3697
* [ES-1172] Check cold imports in half the time by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3694
* [ES-1172] Load only what a document needs in its parser process by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3698
* [ES-1172] Collect no garbage while a test session imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3700
* [ES-1189] Save an MCP catalog refresh when another change notification arrives during it by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3702
* [ES-1172] Compile bytecode while the test job waits for downloads by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3701
* [ES-1172] Install SugarBun's JavaScriptCore without refreshing every package list by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3703
* [ES-1172] Start renamed slow tests first before their times are recorded again by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3704
* [ES-1172] Fail the test that commits a schema change to the shared database by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3695
* [ES-1172] Record test durations from three current main runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3706
* [ES-1172] Stop six tests from sitting out real timeouts and repeated setup by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3707
* [ES-1172] Run the affected tests before a push instead of a full preflight by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3711
* [ES-1172] Start fewer local test workers when the machine is busy by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3705
* [ES-1172] Skip the bytecode compile in the mutation gate by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3709
* [ES-1191] Wake conversation readers when the outbox commits a part by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3710
* [ES-1172] Replay the migration history once per upgrade these tests are about by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3690
* Stop publishing a web app Docker image by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3712
* [ES-1172] Fix a race in the prompt seeding lock test by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3714
* [ES-1172] Size the large-result and image tests to just past the limits they prove by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3699
* [ES-1172] Always run local tests that are newer than the test map by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3717
* [ES-1172] Stop the quick start waiting 30 s for Redis to be probed by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3713
* [ES-1172] Keep background tasks in integration tests off the live internet by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3719
* [ES-1172] Record coverage only for the lines a pull request changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3718
* [ES-1190] Keep OAuth MCP tools for up to 75 seconds while another tool change is checked by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3720
* [ES-1172] Refresh recorded test durations every day when shards drift by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3686
* [ES-1172] Keep a test's invalid tenant metadata out of other workers' database scans by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3715
* [ES-1172] Wait for background work to settle instead of sleeping 2 s by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3716
* [ES-1172] Make the test map fit every Python, and replace one that does not fit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3721
* [ES-1172] Record the test map every hour main has new commits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3726
* [ES-1172] Stop bootstrapping a catalog per test in Lab and evaluation tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3708
* [ES-1172] Prove several data-view rules in one chat turn instead of one turn each by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3735
* [ES-1172] Always change the signature in the forged OAuth state test by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3724
* [ES-1172] Let a manual Test durations run lower the minimum gain by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3727
* [ES-1172] Start the deciding CI jobs without waiting for the change check by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3728
* [ES-1172] Build the quickstart's two images at the same time on pull requests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3731
* [ES-1172] Wait on the event instead of the clock in seven integration test groups by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3736
* [ES-1196] Let users without admin access chat in the web app by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3737
* [ES-1172] Let the required test check only check, and report results in their own job by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3734
* [ES-1172] Record the durations of the newest run's tests only by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3742
* [ES-1196] Deploy a second, chat-only site by hand, with an optional notice by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3741
* ci: refresh recorded test durations by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3745
* [ES-1172] Store the user's time zone before the query budget test counts a turn by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3747
* Honor configured artifact placement and use tenant-bound tools for native specs by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3752
* [ES-1172] Replay old migrations once per test run instead of once per migration test by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3750
* [ES-1172] Prove several eval improver rules in one chat instead of one evaluation each by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3746
* [ES-1193] Add a setting that limits a tenant's members to chatting by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3744
* [ES-1172] Give lint and typecheck 8 cores, and move lint's import checks to typecheck by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3748
* Bring tool.py back under the module size limit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3755
* [ES-1172] Stop local tests that hang, and runs whose command is gone by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3749
* [ES-1172] Select fewer tests for new files, added imports and shared fixtures by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3751
* [ES-1172] Stop the image history tests from changing the shared tenant's guardrails by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3758
* [ES-1172] Hold the Stop dispatch the idle manager test means to hold by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3756
* [ES-1199] Confirm a stop only after the stopped work halts by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3759
* [ES-1172] Stop make test-changed after 2 minutes and say what was left to CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3760
* [ES-1197] Refuse a tool whose tenant ID is unknown, and stop writing tenant IDs into shared tools by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3753
* [ES-1172] Split the web browser suite over six machines by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3761
* [ES-1174] Let scope levels declare enter, grant and create rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3743
* [ES-1175] Ship A2MDX views and example data beside extension artifacts by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3738
* [ES-1172] Load the browser image for the web shards from the cache by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3764
* [ES-1178] Add public tenant helpers and advisory Core version ranges for extensions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3762
* [ES-1172] Stop tests from leaving the shared tenant's settings changed by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3768
* [ES-1172] Fail integration tests that reach the network by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3725
* [ES-1172] Prove agent messages, the frozen prompt and candidate setups with fewer turns by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3765
* [ES-1180] Discover authorized tenants and member scopes before runtime exchange by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3757
* [ES-1173] Let scope resolvers opt into conversation and personal memory policies by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3766
* [ES-1179] Report unused extension declarations at startup and in CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3740
* [ES-1172] Do only the redaction or the fingerprint a configuration check needs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3771
* [ES-1172] Retry failed wakes at once in tests and skip to the last allowed child message by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3772
* [ES-1181] Add optional scope management and access grants to Core by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3769
* [ES-1176] Declare, validate and edit scoped extension settings and secrets by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3767
* [ES-1186] Check Region and Plant access with a Northwind example extension by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3773
* [ES-1183] Draw workspace scopes from Core discovery and level rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3763
* Align authored artifact output and editable visual rows by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3774
* [ES-1201] Keep sign-in identity separate from the runtime scope provider by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3775
* [ES-1183] Manage scopes and direct access through Core’s per-level operations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3776
* [ES-1184] Correct extension imports and the Hello walkthrough by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3778
* [ES-1186] Check Northwind scope selection in the shared web smoke job by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3777
* [ES-1184] Report inactive extension providers without changing selection by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3779
* [ES-1184] Add setup(af) as an extension registration option by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3780
* [ES-1184] Add an isolated extension test kit for checkouts and wheels by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3781
* [ES-1203] Let members browse through scopes they cannot enter by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3782
* [ES-1184] Run the first extension guide in CI and preserve reference links by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3783
* Keep outstanding requests open after an artifact rejection by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3784
* [ES-1182] Serve per-scope caching reports from Core with verified coverage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3785
* [ES-1053] Remove the tenant provisioning workflow; run it from agentflow-infra by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3786
* [ES-1186] Run Northwind smoke on web, scope and sign-in PRs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3787
* [ES-1206] Bring the old web repo's latest merges into web/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3788
* [ES-1133] Add a separate static-key / symmetric (HS256) JWT verifier for simple self-hosting by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3722
* [ES-1172] Start the Python sandbox from precompiled files by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3770
* [ES-1133] Move docs-site authentication pages to the current settings and SDK by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3793
* [ES-1054] Move Core's Python code under agentflow_core before the first public release (docs) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3792
* [ES-1196] Let the chat-only deploy start by granting Web CI's permissions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3789
* [ES-1207] Wait for Knowledge Base details to settle before clicking Close by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3791
* [ES-1210] Remove unused root files and replace the CLAUDE.md symlinks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3794
* [ES-1135] Migrate Agent-as-MCP-Server upstream login from Auth0 to generic OIDC by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3795
* [ES-1210] Move the local and budget-lab Compose files and sql/ out of the root by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3796
* [ES-1172] Read a failed wake's error before its retry can start by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3797
* [ES-1134] Allow extensions to plug in custom machine-to-machine (M2M) authentication by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3798
* Render carousel, split and gallery groups in web chat by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3800
* docs: unify docs-site into docs, overhaul documentation, and refresh README by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3799
* Exercise lazy chart loading in chat layout regression by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3801
* [ES-1214] Record the login issuer on agent MCP connections by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3802
* [ES-1212] Stop startup settings errors from printing rejected values by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3803
* [ES-1213] Refuse malformed sign-ins cleanly and keep tokens out of auth logs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3804
* Start workflow decisions promptly and wake committed callbacks by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3805
* Expose Core tool requirements for agent drafts by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3807
* Reduce database work on inline decisions without changing durable claims by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3808
* [ES-1215] Move the CLI and the npm workspace into packages/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3809
* [ES-1216] Make the budget lab run again by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3810


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.16.0rc1...v0.17.0rc1

## [0.15.0] - 2026-12-18

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.15.0 -->

### What's Changed
#### Other changes
* Release 0.14.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3583
* fix(knowledge): give PDF image capture a dedicated timeout by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3313
* fix: isolate generation retirement failures from funder recovery by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2983
* [ES-155] Keep partly unreadable PDFs indexable by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3584
* [ES-1042]: Move Markdown report previews beside attachment rendering by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3585
* Release 0.13.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3586
* [ES-1042]: Move Slack installation and routing into the Slack package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3588
* Revert "[ES-1096]: Require AgentFlow agents to run preflight before every push" by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3589
* [ES-1042]: Move conversation management and block new service modules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3590


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.14.0...v0.15.0

## [0.16.0rc1] - 2026-12-18

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.16.0rc1 -->

### What's Changed
#### Other changes
* Release 0.15.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3592
* [ES-1102] Skip CI steps covered by a matching Bugspray receipt on member PRs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3591
* Enable native charts and tables by default for new agents by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3593
* ES-1109 Guard locked environments against vulnerable orjson releases by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3594
* [ES-1108] Check prewarm admission and select mutation tests for guarded changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3595
* [ES-1110] Coordinate chat admission, Redis lease renewal and sender cancellation tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3596
* [ES-1121] Reuse pinned Docker inputs across fresh preflight checkouts by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3598
* [ES-1119] Benchmark AgentFlow preflight on pinned changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3597
* ES-1120 Cut repeated tenant setup in AgentFlow integration tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3599
* [ES-1122] Bound concurrent preflight checks across isolated worktrees by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3600
* [ES-1125] Run registered suites in isolated preflight lanes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3602
* Release 0.14.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3604
* [ES-1124] Isolate mutation shards and reuse one migrated template per gate by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3603
* docs(docs-site): import Mintlify docs site from agentflow-docs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3605
* docs(docs-site): port hydration retention concept page (from agentflow-docs#26) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3606
* ci(docs-site): add lightweight docs-site CI workflow by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3607
* docs(docs-site): align OpenAPI reference with canonical contracts spec by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3608
* docs(docs-site): port core PRs 1423-1434 from agentflow-docs#40 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3609
* ES-1123 Bound local pytest workers and validate partition reports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3601
* ES-1096 Require fast preflight before every AgentFlow PR push by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3612
* ES-1107 Enable Phase A preflight receipts for eight AgentFlow CI jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3611


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.15.0rc1...v0.16.0rc1

## [0.14.0] - 2026-12-18

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.14.0 -->

### What's Changed
#### Other changes
* Release 0.13.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3557
* [ES-1046]: Separate tool execution and progress streaming from Tool by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3558
* [ES-1047]: Split batch storage, MCP catalog updates and artifact stream parsing by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3560
* [ES-1096]: Give the conversation artifact listing test its own catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3562
* [ES-1046]: Separate LiteLLM request preparation, streaming and usage accounting by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3563
* [ES-1046]: Separate tool runner setup and results from batch execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3561
* [ES-1042]: Move tenant model settings and provider resolution into their own package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3559
* [ES-1042]: Let the dead-code checker verify exact file renames by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3566
* [ES-1046]: Separate the agent turn loop from streaming and response handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3565
* [ES-1042]: Move the background goal guard beside the follow-up runners by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3567
* [ES-1042]: Move pending questions into the chat runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3568
* [ES-1042]: Move ownership activation beside the catalog writers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3569
* [ES-1042]: Move the ownership reference query into scoping by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3571
* [ES-1048]: Split long and complex functions and enforce both limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3564
* [ES-1042]: Move resource bindings beside the other scoped stores by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3573
* [ES-1042]: Move effective configuration beside its scoped inputs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3574
* [ES-1042]: Move root-turn transaction guards beside their database authority by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3575
* [ES-1042]: Move approval coordination beside tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3577
* [ES-1042]: Group model request snapshots and replay checks together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3578
* [ES-1042]: Move tenant bucket setup and teardown into storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3579
* [ES-1042]: Move artifact state and approval handling into the artifacts package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3580
* Preserve agent-owned scoped instructions during prompt bootstrap by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3572
* [ES-1096]: Require AgentFlow agents to run preflight before every push by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3581
* Rehearsal: create the tenant bucket from either S3Service path by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3582


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.13.0...v0.14.0

## [0.15.0rc1] - 2026-12-17

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.15.0rc1 -->

### What's Changed
#### Other changes
* Release 0.14.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3583
* fix(knowledge): give PDF image capture a dedicated timeout by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3313
* fix: isolate generation retirement failures from funder recovery by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2983
* [ES-155] Keep partly unreadable PDFs indexable by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3584
* [ES-1042]: Move Markdown report previews beside attachment rendering by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3585
* Release 0.13.0 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3586
* [ES-1042]: Move Slack installation and routing into the Slack package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3588
* Revert "[ES-1096]: Require AgentFlow agents to run preflight before every push" by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3589
* [ES-1042]: Move conversation management and block new service modules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3590


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.14.0rc1...v0.15.0rc1

## [0.13.0] - 2026-12-16

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.13.0 -->

### What's Changed
#### Features
* feat(evals): repeat frozen questions and report first-attempt variance by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2988
#### Other changes
* ci(migrations): lock merged migration history in versions.lock (MIG-2, C19) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2927
* Allow complete Bugspray workflow suites to finish by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2837
* Release 0.8.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2934
* Central route authorization policy registry + mutating-route gate (SEC-2, C26) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2931
* Revert the CORE_EVAL_TIMEZONE re-export from framework.evals.reference by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2928
* Make evaluation question set creation idempotent by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2942
* ci: always run CI and quickstart so required checks report on docs-only changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2939
* Rules engine: one runner, one baseline, one file per rule by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2938
* fix(stop): stopping an agent also stops the updates it was in the middle of sending by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2945
* ci(extensions): snapshot the public extension API; examples/docs import public roots only (LAYER-3, C24) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2935
* ci(layering): import contracts with explicit edge baselines (LAYER-1, LAYER-2, OBS-3; C23) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2933
* Delete 23 unused functions, classes and members (ORG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2946
* OBS-1/OBS-2: annotate instead of log-and-reraise in postgresql.py by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2952
* OBS-2: event names for batch, execution and cancellation logs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2955
* rules: QRY-1/3/4 gates on the rules engine (B11) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2930
* feat(config): env-flag registry with remove-by enforcement + generated configuration reference (CFG-1, CFG-4; C28) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2937
* feat(database): runtime nested-lease detector in TenantDatabaseRegistry.session (C21, QRY-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2932
* Aggregate feedback quality over Analytics date bounds by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2960
* feat(database): table lifecycle registry and DATA-7 gate (C20) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2949
* Supervised background workers: supervise + run_per_tenant_poller, while-True ratcheted to 0 in block mode (ASYNC-3, C27) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2954
* Keep Chat available when personal Wiki scope is absent by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2966
* refactor(data): hoist the 36 imports kept lazy for source-patching tests (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2861
* Rules engine stage 3: AF002-AF005, ERR-1 envelope and NEUT-1 gates become rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2953
* TEST-4: replace long sleeps and wall-clock asserts with events and ordering by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2947
* C30: hermetic unit and component tiers (pytest-socket, service-free conftest, diff-cover) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2951
* refactor(billing): import get_model_spec at module level in request_price_ceiling (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2961
* OBS-1/OBS-2: annotate instead of log-and-reraise in catalog mixins by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2970
* test(llm): fake LLM protocol tests at the tenant and transport seams (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2943
* TEST-2: integration prerequisites fail instead of skipping (env-skipif → 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2959
* [ES-1002] Export HTML review decks as PDF attachments by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/2759
* Improve KB retrieval concurrency and runtime cleanup by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2985
* Bind eval persistence tests to disposable tenants by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2987
* Retry database admission within evaluation jobs by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2990
* Release 0.9.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2989
* C26: migrate group 3 routes onto the authorization policy registry (SEC-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2975
* refactor(endpoints): name database sessions and errors without importing SQLAlchemy (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2963
* feat(database): write_scope and tenant session scopes; type session_scope (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2972
* Gate dead code with a shrink-only vulture ratchet (ORG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2941
* refactor(database): named timeout profiles replace hand-set Postgres timeouts (C21, QRY-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2964
* refactor(endpoints): read retained definition versions through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2991
* fix(runs): a stop signal during settlement no longer leaves the run open by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2993
* Route authorization group 0: 77 mutating routes declare registry policies (SEC-2, C26) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2948
* refactor(batch): framework/batch data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2996
* Rules engine: zero debt (block by default, --debt report, auto-flip at 0, waivers need a declared case) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2992
* ORG-3: delete dead app, config and tools definitions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2979
* ORG-3: delete dead code in framework/{database,evals,execution,goals,integrations,knowledge} by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2974
* refactor(database): grants, catalog, wiki and search mixins take a session (QRY-1, -34) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2995
* Improve eval scheduling and scoring reliability by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2986
* fix(database): restore write_scope and tenant session scopes that #2993 reverted by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3026
* refactor(types): declare ORM columns as typed Mapped attributes (TYPE-1, pyright 966→570) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2936
* Add the built-in Agentflow Designer agent by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3096
* C25/ERR-2: error-code registry, one error envelope, coded errors for extensions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2957
* style(evals): compact configuration import to satisfy module budget by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3109
* ORG-2: one RFC 9110 Retry-After parser for LLM providers, connections and web search (CQ-111) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3063
* Revert AgentFlow Designer in Core by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3108
* ORG-3: delete dead code in framework/{agents,artifacts,budget,connections} by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2971
* fix(sandbox): RPC frames on their own channel, bounded worker output, rlimits; channel contract tests (CQ-066, C31) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3059
* ci(lint): reject silent reverts from a stale base by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3075
* Extension migrations run in core's timeout envelope, under a public-DDL guard (MIG-4, CQ-092) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3037
* config(sse): split MAX_SSE_CONNECTIONS into PER_REPLICA and FLEET caps (CQ-067) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3012
* Vendor-neutral observability: typed backend interfaces, optional [datadog] extra, per-signal switches, bounded tags, no-extras CI job (OBS-3, C29) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2962
* Worker heartbeats, one-deadline shutdown, ASYNC-3/tenant-loop rule (CQ-026) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3025
* rules: B16 test ratchets (TEST-2, TEST-3) and an ORG-2 services file-count cap by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2913
* fix(sse): shielded, bounded disconnect cleanup; cancel_on_disconnect is required (CQ-068) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3030
* ERR-1: raise ApiError in app/endpoints (_artifact_* .. conversations), wire-neutral by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3106
* logging: expected conditions log at WARNING; count tool argument failures (CQ-119) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3103
* fix(artifacts): a cancelled partial artifact write task stays cancelled by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3077
* ORG-1: share pre/post-flight accounting between create_chat_completion and create_response (CQ-111) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3076
* Allow extensions to handle Slack message buttons by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/3112
* logging: exc_info=True outside a handler no longer renders NoneType: None (CQ-053) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3053
* fix(main): green the rules job; QRY-3 fixes name apply_profile() by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3114
* test: load tiktoken encodings offline from litellm's pinned cache by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3009
* perf(mcp): compile MCP schema validators once per tool; hoist static TypeAdapters (CQ-087) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3152
* ci: PR-comment steps can never fail a check; poll the contract analysis once a minute by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3137
* Separate memory permissions and authorize recall provenance by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3016
* refactor(knowledge-bases): move KB catalog queries out of the endpoints (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2968
* refactor: share duplicated private helpers across their callers (ORG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3017
* refactor(tenancy): one require_current_tenant replaces five local tenant guards (CQ-074) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3055
* ci: remove the context-routing workflow; guard per-tenant poller binding in the unit suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3166
* fix(redis): INCR and EXPIRE in one MULTI (CQ-086) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3142
* refactor(services): Slack, integrations and tenant mapping data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3144
* feat(workers): reap scheduler executions, Slack receipts, client-request fences and finished batch jobs (CQ-030, CQ-031) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3098
* feat(database): per-subsystem lease attribution and a peak-concurrency budget in the load harness (C22) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2956
* refactor(workers): snapshot and trace-phase reapers delete in bounded batches (DATA-7) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2958
* refactor(database): memory mixin methods take a session (QRY-1, -16) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2998
* test: api_client / act_as fixtures and a dependency-overrides backstop (CQ-079) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3115
* refactor(icons): move icon library queries into a framework store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3011
* refactor(catalog): read catalog origin evidence through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3015
* refactor(database): agent catalog methods take a session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3033
* rules: machine checks for ASYNC-2 and SEC-6 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3083
* refactor(tools): result_cache uses the CachedResult ORM table; DATA-6/table blocks at 0 (CQ-095) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3141
* fix(catalog): close the draft lock session before a losing retry reads the saved resource by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3165
* fix(knowledge): retry each embedding batch, not the whole KB build (CQ-070 step 1, QRY-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3050
* ci(cold-imports): one 8-core job instead of four 2-core shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3167
* test: global-app overrides in tests/api and tests/unit through the fixtures (CQ-079) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3134
* rules: port import layering and test-skip gates; external rules for heavy gates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3092
* feat(api): capped limit on catalog list routes (QRY-4/list-route-limit 25 -> 11) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3010
* rules: port check_migrations and check_schema_conventions (MIG, DATA) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3091
* refactor(validation): one exact-string validator family; ban require_non_empty_str (CQ-074, ORG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3039
* docs(architecture): tenant identity is provenance or routing-by-data (CQ-036) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3094
* test: integration overrides through the fixtures; admins carry the signed scope (CQ-079, CQ-128) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3135
* refactor(types): type framework/database and framework/utils end to end (TYPE-1, TYPE-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3180
* rules(QRY-5): case every S608 waiver, block S608, add QRY-5/formatted-sql by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3078
* test: DEV_AUTH_BYPASS off in tests; AF-6 and AF-7 gates (CQ-128, CQ-079) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3136
* refactor(async): bounded_gather replaces semaphore_gather and Semaphore+gather fan-outs (CQ-103) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3101
* Use public backoff options in worker restart test by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/3129
* rules: fix the two pyright warnings in AF-7 that turned main's typecheck red by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3182
* rules(ERR-4): exception text in client responses and logs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3079
* refactor(types): type framework/services, part 1 (TYPE-1, TYPE-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3185
* refactor(types): type framework/services, part 2 (TYPE-1, TYPE-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3191
* rules(B17): dict[str, Any], unbounded gather, module globals, PostgreSQLDatabase surface by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3088
* ORG-3: delete dead definitions in scripts/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2981
* mutation gate: retarget M91/M92 at the hoisted exception names by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3196
* refactor(app,tools): validators use the shared exact-string predicates (CQ-074, ORG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3043
* refactor(database): split attachments and call-id lookups into sibling mixins; attachments take a session (ORG-1, QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3089
* fix(endpoints): tool deletion, prompt-block update and attachment snapshot tests stop nesting tenant sessions (CQ-009) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3181
* refactor(database): owns_session catalog writes use write_scope; endpoints open the transaction (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3014
* ci: let main runs finish, and stop spending the installation API quota on polling and paging by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3198
* refactor(types): type app/ endpoints and helpers (TYPE-1, TYPE-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3199
* rules: each DATA rule states its own mode, so --update can flip it to block at 0 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3200
* C26: route policies for group 1 (77 routes) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2977
* Auto promote: ignore stuck queued Release cuts, tolerate API rate limits, run every 3 hours by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3195
* fix(rules): QRY-1 mixed-session-styles counts every scope helper as converted by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3201
* chore(rules): waive startup registries under ASYNC-3/module-global-state (152 -> 124) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3209
* QRY-5: no formatted SQL on runtime paths (formatted-sql 20→12) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3204
* fix(async): bound data-sized gathers with bounded_gather; ASYNC-3/unbounded-gather 27 -> 0, block by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3205
* refactor(streaming): one owner for the artifact-type vocabulary caches (ASYNC-3/module-global-state -6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3214
* LAYER-1: first-party framework code stops importing bundled tools; bundled-content is block at 0 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3208
* refactor(cache): owned LruCache for module-level caches; ASYNC-3/module-global-state 124 -> 118 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3213
* feat(rules): checkable process-singleton waiver case; ASYNC-3/module-global-state 112 -> 104 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3216
* SEC-6: uploaded file names never pick the temp path; unsanitised-path-join is block at 0 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3203
* QRY-5: quoted, validated identifiers in tenant lifecycle SQL (formatted-sql 20→8) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3212
* refactor(startup): StartupSlot owns app-registered framework callbacks; ASYNC-3/module-global-state -9 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3219
* Store the last six json columns as jsonb with jsonb_typeof CHECKs (CQ-034, DATA-3 at 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3143
* fix(budget): read_budget_status reads the enforced funder authority, not a dead table (CQ-011) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3024
* ci(api-contract-comment): skip with a notice when the installation is short of API quota by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3223
* ci(code-reviewer): skip rebase-only pushes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3224
* refactor(questions): QuestionManagers owns per-loop managers; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3221
* refactor(async): LoopLocal / LoopKeyed owners for per-loop semaphores and locks (ASYNC-3/module-global-state 118 -> 113) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3215
* fix(database): one liveness predicate per entity; paired lifecycle flags must agree (CQ-093, DATA-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3155
* fix(release): stage baseline assets before migration rehearsals by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3217
* refactor(async): loop-scoped owners for OAuth refresh locks, tool pools, KB gates and legacy text cache; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3225
* refactor(cache): bounded owners for log-once sets and per-key caches; ASYNC-3/module-global-state 104 -> 96 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3218
* refactor(identity): typed token_use, principal predicates, no getattr principal reads; SEC-5 blocks at 0 (CQ-064) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3140
* refactor(database): one utc_now_naive + DATA-2/naive-clock rule (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3020
* refactor(database): ReadinessDatabase owner replaces healthcheck globals; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3229
* refactor(redis): per-loop SharedRedis owner replaces redis_pool globals; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3226
* chore(rules): waive bedrock_identity's locked, bounded caches; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3233
* refactor(async): loop-scoped interim-wake permits and web-search provider gates; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3230
* refactor(cancellation): ActiveCallRegistry owner replaces ACTIVE_CALLS/poll-task globals; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3232
* refactor(state): process latches become threading.Event; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3222
* refactor(llm): per-loop budget counter Redis via SharedRedis(build=...); ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3234
* ci(code-reviewer): bound the review step at 15 min, stay green on timeout by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3239
* feat(database)!: MCP tables store timestamptz (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3051
* refactor(async): LoopKeyed/LoopLocal for slide gates, prompt-read gates, agent-build in-flight reads; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3236
* refactor: import-time stateless services and brand Jinja env; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3240
* refactor(database): retire 20 unread tables from the ORM; block unreferenced tables (CQ-011) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3156
* ci: temporary installation-quota logging (code-reviewer, API contract comment, stack-e2e) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3243
* ci: temporary installation-quota logging in every PR workflow job by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3244
* refactor: cached YAML configs via functools.cache, workflow event catalog owner; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3242
* fix(database): archived_at is the one lifecycle column of the paired-flag tables (CQ-093 stage a, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3176
* fix(llm): free abandoned LiteLLM streams without setting ContextVars (hamt_bitmap_node in mutation gate 2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3241
* refactor(budget): FunderRuntime owner replaces funder_runtime globals; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3231
* refactor(async): per-loop MCP session pools and stream wake states, follow-up stop owner; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3237
* refactor(async): ClientRegistry for url_context, web_search and provider-metadata clients; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3238
* refactor: mention/artifact discovery state owners; waive startup prompt-root registry; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3245
* refactor: KB registry and sleep-time local state owners; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3246
* refactor: _LocalRunState owner for detached-run fallback state; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3247
* feat(database)!: goal tables store timestamptz (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3171
* fix(tests): repoint sleep-time pricing gate refs after #3246 (M32, maintenance progress) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3248
* refactor: pgbouncer-mode and KB writer identity owners, cached semantic boundary model; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3249
* Pass Slack request context through existing turn-scoped prompt blocks by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/2973
* refactor(llm): SharedHttpPool owner replaces http_client globals; ASYNC-3/module-global-state -5 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3227
* refactor: nested-lease monitor owner, in-place budget contribution restore; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3250
* refactor: _FallbackLocks owner for in-process request locks; ASYNC-3/module-global-state -1 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3251
* chore(async): waive client and supervised-loop registries as import-time; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3252
* refactor(types): clear framework/ pyright warnings (TYPE-1, TYPE-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3207
* refactor: slot owners for the application and EnhancedLogger singletons; ASYNC-3/module-global-state -2 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3255
* CQ-034: promote batch_jobs/tools/conversation_runs JSONB keys to generated columns (DATA-3/promoted-jsonb-key at 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3189
* refactor(async): per-loop fire-and-forget task registry; ASYNC-3/module-global-state -1 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3254
* refactor(types): name open service and endpoint shapes; TYPE-2 44→21 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3259
* refactor: owners for usage stage reads, idle watchdogs, MCP local runs, shared embedders; ASYNC-3/module-global-state -4 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3256
* refactor(lifespan): worker tenant discovery owner; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3257
* refactor(llm): one owner for provider model access caches; ASYNC-3/module-global-state -3 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3258
* feat(database)!: catalog, memory and wiki tables store timestamptz (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3164
* refactor(types): TYPE-2/dict-any 21→0, now block by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3261
* refactor(auth): JWKS client owner; ASYNC-3/module-global-state at 0, now blocking by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3260
* perf(logging): redact EnhancedLogger records once, at the source (CQ-120) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3262
* feat(database)!: evaluation tables store timestamptz (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3099
* fix(logging): keep the head and tail of long tracebacks (CQ-121) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3263
* feat(logging): named loggers, caller source location, stacklevel fix (CQ-056) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3264
* fix(database): exact NUMERIC execution_metrics.total_cost; document LLM spend stores (CQ-037) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3158
* Drop tenant labels from cached_results, scheduled_job_executions, slack_oauth_states and batch metadata (CQ-036) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3178
* fix(logging): JSON root handler via configure_logging(); stdlib loggers onto get_logger (CQ-054) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3267
* ci: review once per PR, add a re-review label, remove the quota logging by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3272
* chore(obs): stable event names on agent factory and registry warning+ logs (CQ-118) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3271
* fix(scheduler): execution reaper no longer filters on the tenant_id column #3178 dropped by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3273
* fix(outbox): typed claim state, usage child table, shared SKIP LOCKED claims (CQ-033) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3210
* fix(database): CHECK every closed vocabulary; store canonical resource types (CQ-035, DATA-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3160
* feat(database)!: conversation tables store timestamptz (CQ-038, DATA-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3177
* fix(database): every internal <entity>_id has an FK or a declared exemption case (CQ-096, DATA-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3153
* CQ-094: merge the four OAuth flow-state tables into oauth_flow_states (DATA-7/oauth-flow-state-store at 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3190
* refactor(conversations): drop the cached_results DELETE the FK cascade already does (CQ-096 follow-up) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3275
* feat(database)!: drop the tenant_month_spend counter (CQ-037, migration 0472) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3174
* rules: DATA-4 tenant-column and tenant-filter gate with a provenance allowlist (CQ-036) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3179
* fix(rules): slack_bots.is_active is an operational toggle, exempt from DATA-5/lifecycle-flag (CQ-093) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3277
* fix(database): drop redundant tenant-label filters and retire DATA-4/tenant-identity (CQ-036) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3278
* fix(memory): automatic recall without a user recalls nothing by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3279
* refactor(db): drop the legacy lifecycle pairs behind archived_at (CQ-093 contract, DATA-5, DATA-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3276
* feat(migrations): model_retirement_v2 for revisions after 0480, and MIG-5/retired-helper guarding the frozen helper by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3281
* ci: rebalance test shards from current durations and add a fourth unit shard by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3280
* fix(database): agent_mcp_servers.archived_at is the server grant's lifecycle column (CQ-093 stage b, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3282
* chore(obs): stable event names on warning+ logs in app and framework/agents (CQ-118) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3268
* chore(obs): stable event names on warning+ logs in framework/services and streaming (CQ-118) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3269
* refactor(database): delete test-only PostgreSQLDatabase methods (LAYER-2 257→254) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3202
* fix(database): mention_types.archived_at is the mention type's lifecycle column (CQ-093 stage c, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3284
* ERR-4: SQLAlchemy engines hide bound parameters in error text (CQ-012) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3090
* fix(slack, integrations): take the authorization and attention sessions outside the held one (CQ-009, QRY-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3151
* LAYER-1: framework-internal layer contract and mutual-pair count (CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3068
* refactor(obs): add context instead of logging before re-raise; OBS-1 at 0, block (CQ-055) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3265
* test(unit): hoist shared fixtures into the unit conftest (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3122
* test: wait on events instead of sleeping in unit/component tests (TEST-3/slow-sleep) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3007
* TEST-3: fake billing/snapshot/pricing collaborators at their homes, not in litellm_service (1/4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3131
* refactor(types): pyright warnings 89 -> 5; the warning baseline only shrinks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3283
* TEST-1: generated test-doc tables and a gate on test-doc markers and paths (CQ-075) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3116
* refactor(content): builtin_prompt_root moves to framework.content_paths (LAYER-1, CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3082
* QRY-4: per-item-await to 0; trial chunking is not pagination by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2997
* test(org-2): import registry names from framework.tools.registry in unit and component tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3036
* Stop app.extension_artifacts re-exporting private modules (LAYER-3, CQ-039) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3023
* fix(time)!: aware clock for guardrail settlement, cancellation events and the goal turn budget; DATA-2/naive-clock at 0, block (CQ-038) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3274
* fix(agent-lab,compaction): manual compaction passes its memory policy; NULL descriptions become ""; pyright baseline [] by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3286
* chore(obs): stable event names on warning+ logs outside the at-cap modules (CQ-118) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3287
* test: concurrent-request stubs run on their own task; drop stale job_store holders (CQ-009) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3183
* TEST-3: fake llmobs/tracing at their homes, not in litellm_service (2/4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3132
* fix(evals): legacy demo simulation reports a neutral persisted flag (NEUT-1, CQ-002) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3047
* refactor(document-parsing): html_pdf input limit moves to the native worker (LAYER-1, CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3085
* Add make test-db SHARD=i/N, test-changed and test-env; audit the slowest DB-tier modules (CQ-127) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3127
* refactor(timeline): move assistant metadata to framework/billing; timeline event names (CQ-118) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3289
* docs(migrations): one forward-only downgrade policy; make db-downgrade refuses frozen history (CQ-021) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3022
* test(org-2): import registry names from framework.tools.registry in integration tests (1/2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3038
* refactor(knowledge,memory): hoist LAYER-1 function-level imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2980
* refactor(streaming): SSE admission is one replaceable SseCapacity; tests install it instead of patching privates (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3291
* fix(database): agent_skills/agent_artifacts.archived_at is the link's lifecycle column (CQ-093 B2x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3288
* refactor(vision): MCP image normalization moves into framework.vision (LAYER-1, CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3086
* rules(TEST-3/slow-sleep): count clock-measured durations, not field names by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3124
* SEC-6: bounded pipe reads; unbounded-pipe-read is block at 0 by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3211
* test(model-council): drop the no-op _ensure_initialized patches (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3292
* ci: run the database tests as one xdist job that migrates once by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3285
* fix(migrations): freeze kb_cache_fingerprint_v1; lint every migration helper for live imports (CQ-019) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3031
* refactor(batch): webhook delivery gets its own module; tests fake it there and install the agent registry (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3293
* refactor(agent-lab): read and write Agent Lab rows through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3062
* test(agent-lab): fake the session store instead of private Agent Lab helpers (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3117
* fix(knowledge): bound KB vector search depth and time (CQ-099) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3139
* fix(database): drop the last five tenant label columns; DATA-4 tenant-column and tenant-filter block at 0 (CQ-036) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3290
* Ship the default-deny Core import checker; run it on hello_extension in CI (LAYER-3, CQ-039) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3070
* test(org-2): import registry names from framework.tools.registry in integration tests (2/2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3040
* test: fake cancellation's Redis at the shared pool; approval polling reads its setting (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3294
* migrations: batched resumable backfill_v1 helper; MIG-5 hot-table lint covers 18 tables (CQ-090) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3046
* feat(api): capped limit on MCP, connection, Slack/Teams, KB template and conversation artifact list routes (QRY-4/list-route-limit 14 -> 0 with #3010) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3149
* refactor(org-2): import re-exported names from their defining modules; add ORG-2/re-export-shim rule by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3018
* refactor(framework a-k): validators use the shared exact-string predicates (CQ-074, ORG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3044
* test(llm): script provider model lists at the metadata HTTP client (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3296
* fix(database): agent_tools.archived_at is the tool link's lifecycle column (CQ-093 B3x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3295
* test: stop security tests leaking NullPool engines; wait for the OOM sandbox worker to exit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3297
* TEST-2: missing prerequisites fail instead of skipping (in-body skips, Deno/Pyodide gates, import-time TENANT) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2982
* refactor(framework l-z): validators use the shared exact-string predicates; ORG-2/local-string-validator blocks (CQ-074) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3069
* perf(knowledge): drop the unused jsonb_ops GIN index on kb_documents.chunk_metadata (CQ-100, DATA-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3056
* refactor(workers): scheduled job data access is one replaceable ScheduledJobExecutionStore (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3299
* refactor(agents): read portable agent resources through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3021
* test(unit): give divergent same-name fixtures descriptive names (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3125
* fix(rules): QRY-4/offset ignores a literal OFFSET 0 planner fence by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3186
* fix(agents,knowledge): system KB sync and agent creation stop nesting tenant sessions (CQ-009) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3175
* refactor(org-2): delete legacy re-export shims with no remaining consumers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3073
* test(integration): give divergent same-name fixtures descriptive names, part 1 (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3001
* test(memory): fake sleep-time's collaborators, not its private steps (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3300
* refactor(org-2): import tool_registry from framework.tools.registry in production code by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3035
* refactor(database): conversation page types move into framework.database (LAYER-1, CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3084
* test(endpoints): real principals instead of private guard patches (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3128
* feat(database): compute, log and optionally cap per-process PostgreSQL connections (CQ-083) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3148
* test(framework): fake context-usage and mention-type collaborators, not their private wrappers (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3301
* refactor(evals): evaluation endpoints stop importing the ORM (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3029
* test(integration): give divergent same-name fixtures descriptive names, part 2 (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3002
* fix(database): agent_knowledge_bases.archived_at is the knowledge base link's lifecycle column (CQ-093 B4x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3298
* refactor(org-2): override resolve_conversation_principal from its defining module by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3057
* test: fake thin private wrappers at their public collaborators (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3302
* refactor(exceptions): ErrorInfo moves into framework.exceptions (LAYER-1, CQ-108) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3087
* refactor(org-2): router_catalog owns the mount order, so it is no longer an import-only module by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3064
* fix(database): agent_guardrails/agent_subagents.archived_at is the link's lifecycle column (CQ-093 B5x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3303
* feat(kb,memory,evals): keyset pages for the KB catalog, KB chunk browse, memory lists, eval question sets and eval runs (QRY-4/offset) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3193
* test(component): de-duplicate shared fixture names (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3126
* refactor(slack): Slack endpoints stop importing the ORM (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3032
* refactor(slack): move the Slack turn handler into framework (CQ-045) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3095
* feat(knowledge): record each chunk's embedding model and build fingerprint in typed columns (CQ-098, DATA-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3093
* refactor(org-2): import billing and budget errors from their defining modules, not litellm_service by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3041
* refactor(cancellation): read settled part statuses through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3058
* test(integration/connections): hoist tenant binding and tool registration fixtures (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3000
* refactor(org-2): import DEFAULT_MAX_TURNS from config.agent_execution, not config.settings by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3065
* refactor(integrations): write MCP directory topics through a store (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3034
* fix(database): guardrails.archived_at is the catalog guardrail's lifecycle column (CQ-093 stage c, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3304
* test(unit/framework): hoist shared framework fixtures into a conftest (TEST-3/shared-fixture) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3123
* fix(stop_agent): a stop wins over the stopped child's queued updates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3305
* fix(rules): spawn the engine's worker pool instead of forking it by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3307
* fix(database): skills.archived_at is the skill's lifecycle column (CQ-093 stage c, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3306
* fix(database): slack_user_links.archived_at is the Slack user link's lifecycle column (CQ-093 stage c4x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3309
* ci: one 8-worker unit job instead of four shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3308
* fix(stop_agent): an update a stopped child commits while unwinding is not delivered by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3312
* fix(database): prompt_blocks.archived_at is the prompt block's lifecycle column (CQ-093 C5x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3311
* test(chat admission): release the holder only once the wait is announced by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3315
* ci: run the slow unit tests first on every xdist worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3320
* ci(stack-e2e): run the Bugspray stack suites on three stacks at once by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3318
* test(message_agent): the #3312 tests' parent starts one watcher, not one per wake by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3321
* fix(database): artifacts.archived_at is the artifact type's lifecycle column (CQ-093 C6x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3316
* fix(database): knowledge_bases.published_at and archived_at replace the overloaded is_active (CQ-093 C7x, expand) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3319
* fix(async): stop swallowing CancelledError; ASYNC-2/cancel-swallow gate (CQ-024) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3008
* Default PLATFORM_LLM_API_KEY_SOURCE to environment (CFG-4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2950
* [ES-1061]: Block a migration from dropping what the latest stable release still maps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3322
* [ES-1016]: Judge main's CI without the Bugspray PR runs that GitHub pins to it by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3324
* config: one strict boolean dialect for environment flags (CQ-112, CFG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3052
* [ES-1059]: Put back the lifecycle columns migration 0480 dropped too early by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3323
* [ES-1023]: Only compare a knowledge-base search against chunks embedded by the same model by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3325
* fix(async): auth and S3 off the shared default executor; ASYNC-1/default-executor (CQ-025) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3061
* config: ENCRYPTION_KEY as a validated SecretStr with one master_key_bytes() reader (CQ-113, CFG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3074
* config: bounded numeric environment settings; 0-means-off limits are Optional (CQ-114, CFG-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3080
* fix(redis): bounded Redis clients with socket timeouts; blocking-command pool (CQ-010) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3145
* Rules engine: MIG-2 lock, LAYER-3 extension API and CFG-1 reference gates become block rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3019
* refactor(services): agent messaging and outbox data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3168
* [ES-1029]: Knowledge tests fake public collaborators instead of private steps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3328
* refactor(services): evaluations data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3006
* [ES-1027]: Slack dispatcher tests use the turn-handler test seam and fake the outbox instead of patching privates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3130
* [ES-1029]: Tools tests stop patching private cached-result, audit and council helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3329
* [ES-1027]: Request-preparation helpers get public names so tests stop patching privates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3118
* [ES-1027]: Chat pipeline stages get public names so tests stop patching privates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3119
* [ES-1027]: Execution tests fake real boundaries instead of patching private helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3120
* [ES-1030]: Isolate the tool registry and fake MCP traffic at public seams in integration tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3335
* [ES-1027]: LLM service reads an injectable clock for stream timing and retry backoff so tests stop sleeping by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3013
* [ES-1027]: Integration tests share six common fixtures from the integration conftest by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2999
* refactor(services): tenant config and LLM settings data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3146
* [ES-1027]: Auth tests verify real signed tokens through the JWKS path instead of patching private verifiers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3121
* [ES-1029]: Usage reports read their public settings; tests patch those by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3331
* [ES-1027]: Goal tests use a GoalStore seam instead of patching private goal-service functions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2969
* [ES-1027]: The LLM rate-limit counter Redis gets its own module, and tests patch it there instead of litellm_service by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3133
* [ES-1028]: Give the agent turn loop a public TurnSteps seam so tests stop patching its private methods by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3330
* [ES-1027]: LiteLLMService tests use public fakes instead of patching litellm_service internals by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3138
* [ES-1027]: Integration tools tests give divergent fixtures names that say what they build by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3004
* [ES-1027]: Integration API tests share their HTTP client fixtures from one conftest; divergent ones get descriptive names by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3005
* [ES-1027]: API, system and e2e tests share one ASGI client fixture and give divergent client fixtures their own names by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3003
* test(approval): shorten XREAD on the blocking Redis client the run stream reads by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3338
* [ES-1039]: Page every list by cursor, keep offset working for one release by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3336
* [ES-1023]: Send embedding vectors to Postgres as float arrays instead of text by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3327
* [ES-1032]: Raise ApiError instead of HTTPException in endpoints delegation_events through z by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3107
* [ES-1035]: Stop writing raw exception text into log messages, and build error frames and SSE 503s in the right layer by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3332
* [ES-1036]: Log the traceback in every broad except in framework/services by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3326
* [ES-1032]: Raise ApiError instead of HTTPException in the rest of app/ (middleware, agent start, KB processors) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3333
* [ES-1036]: Log the traceback in every broad except in app/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3334
* [ES-1032]: Convert the last HTTPException raises without changing responses, and block new ones by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3337
* fix(outbox): apply outbox rows without nested tenant sessions (CQ-009, QRY-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3147
* refactor(services): goals data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3150
* refactor(database): postgresql writes without post-commit effects use write_scope (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3163
* refactor(services): approvals, delegation events and nonblocking questions data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3197
* refactor(database): conversation parts and call-id reads take a session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3161
* refactor(services): conversation core and turn lifecycle data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3172
* [ES-1074]: Leftover unit tests fake public collaborators instead of private helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3344
* [ES-1068]: Prompt tests fake public collaborators instead of private helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3346
* fix(stop): a stopped delivery settles cancelled and finalizes its partial segment by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2978
* [ES-1069]: Framework artifact, knowledge, skill and document tests fake public collaborators instead of private steps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3347
* [ES-1071]: Worker, outbox and lifespan tests fake public collaborators instead of private steps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3342
* refactor(services): agent lab, catalog, drafts, artifacts, tools and audit log data access joins a caller's session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3173
* [ES-1023]: Make kb_documents.embedding_model required now, with a trigger that fills it for older releases by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3097
* refactor(database): postgresql reads take a session (QRY-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3162
* [ES-1070]: LLM provider and batch tests fake public collaborators instead of private steps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3349
* [ES-1073]: Memory, trace, budget and infra tests patch public seams instead of private members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3345
* C26: migrate group 2 routes onto the authorization policy registry by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2994
* [ES-1066]: Endpoint tests fake public collaborators instead of private steps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3353
* [ES-1072]: Agent factory, tool, MCP and integration tests stop patching private names by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3348
* [ES-1073]: List the error-code snapshot and restore test hooks in the dead-code whitelist by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3354
* [ES-1070]: Name three test-only seams *_for_testing so main's dead-code lint passes again by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3355
* [ES-1073]: Remove two stale error-code entries from the dead-code whitelist by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3356
* [ES-1070]: Drop two dead-code whitelist entries that name renamed functions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3357
* [ES-1066]: Budget-enforced prewarm integration test uses a real principal by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3358
* [ES-1067]: App tests fake public collaborators instead of private lifespan, goal and eval helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3351
* [ES-1065]: Agent loop and history rebuild tests stop patching private Agent methods by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3350
* fix(locking): verify checkpoint sources and resolve credentials before taking row locks (CQ-084) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3157
* Run customer JavaScript tools on SugarBun; remove Deno by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2614
* [ES-1067]: Agent MCP OAuth tests patch public seams instead of private auth helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3352
* [ES-1035]: Send written error messages instead of raw exception text in API error responses by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3206
* [ES-1037]: Agent tool requirements opens its own session through the shared helper by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3343
* [ES-1021]: Archive conversations with an archived_at timestamp instead of the is_active flag by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3366
* [ES-1078]: Prompt, history and memory tests fake public seams instead of private members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3367
* [ES-1077]: Fake LLM, usage and budget tests at public seams instead of private members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3368
* [ES-1076]: Evaluation tests fake public seams instead of private evals, registry and timeout members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3370
* [ES-1075]: Conversation, root-turn and cancellation tests fake public seams instead of private members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3371
* [ES-1079]: Tool, MCP and OAuth endpoint tests fake public seams instead of private members by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3369
* [ES-1075]: Move the conversation stream projection into its own module so stream tests count public calls by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3373
* [ES-1075]: Make Agent.prepare_request_context public so the frozen-prompt test fakes a public method by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3374
* [ES-1080]: Remove private patches from catalog, KB, batch and tool tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3372
* Carry KB chunks without a source-object key through the 0489/0500 back-fills by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3377
* [ES-1024]: Let a drop migration merge before a stable release by naming the revision it is safe after by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3341
* [ES-1021]: Retire agents with an archived_at timestamp instead of the is_active flag by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3379
* [ES-1024]: Drop the 20 retired budget tables (or move them to a retired schema), and let MIG-6 allow dropping retired tables by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3380
* [ES-1038]: Knowledge-base helpers take the caller's database session by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3362
* [ES-1038]: Agent MCP, agents, bootstrap, topics and memory helpers take the caller's database session by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3363
* Bind MCP and LLM secrets; qualify tenant routing and recovery by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3340
* [ES-1038]: Small packages take the caller's database session instead of opening their own by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3359
* [ES-1038]: Integration, MCP, Slack, Teams, billing and tool helpers take the caller's database session by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3361
* [ES-1038]: App endpoints and settings tools take the caller's database session by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3364
* [ES-1038]: Database writes that wake conversation streams can join the caller's session by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3360
* [ES-1031]: Finish the remaining test rules and block new violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3387
* [ES-1042]: Remove the duplicate settings import for the reserved agent name by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3390
* [ES-1052]: Remove customer infrastructure details from the KB audit guide by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3389
* [ES-1033]: Give conversation errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3388
* fix(deps): replace vulnerable orjson via langsmith 0.16.12 by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3399
* [ES-1043]: Use validated settings and shared Redis and HTTP client factories by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3393
* [ES-1033]: Give integration errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3397
* [ES-1033]: Give scope administration errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3396
* [ES-1033]: Give knowledge-base errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3395
* [ES-1044]: Give warnings event names and manage preview streams through SSE by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3391
* [ES-1033]: Give Agent Lab errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3394
* [ES-1033]: Give evaluation errors specific codes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3398
* [ES-1041]: Move shared helpers and endpoint queries into lower layers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3392
* Let eval runs compare candidate configurations and apply them to the source by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3384
* fix(evals): judge prompt-sourced facts without requiring a tool source by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3403
* Generate and release the SDKs and standalone CLI from AgentFlow Core by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3400
* Add the eval improver agent by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3383
* Run a persistent single-tenant local installation with make local by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3100
* Let the eval improver read only the fields it needs and search wider by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3406
* Show evaluation runs in chat as an evaluation_results artifact by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3405
* fix(evals): share candidate and judge limits across a tenant's evaluation runs by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3404
* fix(evals): improver applies in place unless the user asked for a separate agent by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3408
* Let an evaluation candidate test any agent setup without saving it by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3407
* State the turn limit up front and warn near the end of tool-calling budgets by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3409
* fix(observability): remove the unread request debug-capture contextvar by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3411
* Store request snapshots per piece: readers, sweep and schema (phase 1, writers unchanged) by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3413
* Add GET /agents/{agent_id}/context for the eval improver by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3410
* Apply a candidate's replacement of a composed prompt block as an update by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3417
* Write request snapshots as per-piece manifests behind LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED (off by default; enable only once every pod reads manifests) by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3414
* Publish the Core SDK and CLI under @es-agentflow by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3418
* Give npm publishing its own release switch by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3419
* Avoid an immediate SDK registry read during npm releases by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3420
* Describe request snapshots in the trace by metadata; read content per usage event by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3415
* Show cost and time against gains on the eval improver's apply approval by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3422
* Let members create agents and tools they own by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3412
* Give the eval improver only the prompt blocks and tools it uses by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3424
* Ship the Pyodide package wheels in the Core wheel instead of downloading them from jsDelivr by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3426
* Keep Anthropic argument-less tool calls valid JSON when streamed by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3427
* fix(slack): answer thread replies sent while a turn is in flight by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3428
* Name the tools to acknowledge in the eval refusal's details by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3432
* Complete argument-less streamed tool calls as {} for every provider by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3433
* fix(slack): wait for uploaded images to be ready before sending them by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3431
* fix(agent-lab): lock dispatched slots, fix overrides at dispatch, run shared-editor lanes by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3434
* Fix Agent Lab promotion integrity and apply the agent owner rule by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3435
* Agent Lab: seed from a chat with its full context, recorded settings and tool results by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3437
* fix(slack): read the turn's own Slack thread with the bot token by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3440
* Let agent owners run the eval improver on agents they can change by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3439
* Pin EvalImproverAgent to Claude Opus 5.5 by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3444
* feat(tenants): add installation-owned tenant discovery by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/3425
* Release 0.10.0rc18 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3445
* Agent Lab: compare added tools and guardrails, and promote the winner by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3441
* [ES-1045]: Move chat entry points into their own module by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2929
* [ES-1045]: Split eight oversized app modules by responsibility by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3448
* [ES-1022]: Stop selecting the 16 legacy lifecycle flags by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3446
* [ES-1090]: Install built releases without the checkout's uv config by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3447
* [ES-1041]: Move provider loading into tool discovery and remove the registry shim by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3450
* [ES-1022]: Fix the evaluation validation test after the serializer moved by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3452
* [ES-1022]: Drop 22 old lifecycle columns now covered by timestamps by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3449
* [ES-1041]: Move 65 methods off the database facade and separate shared framework contracts by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3451
* [ES-1091]: Mark the embedded live guardrail case as a known enforcement gap by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3454
* [ES-1041]: Move conversation, checkpoint and catalog operations off the shared database object by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3453
* [ES-1041]: Share model limits, document readers and outbox contracts across packages by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3455
* [ES-1040]: Move runtime imports to module scope and separate tool result previews by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2867
* [ES-1040]: Move 21 service and execution imports to module scope by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2976
* [ES-1040]: Keep the history cache mutation pointed at the moved import by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3457
* [ES-1041]: Move artifact, catalog and conversation writes into dedicated stores by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3456
* [ES-1042]: Move Agent Lab conversation and replay helpers into their own package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3461
* [ES-1094]: List AgentFlow PR checks and run them locally on the merged code by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3458
* [ES-1091]: Use the lowest supported reasoning effort for structured guardrails by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3460
* [ES-1042]: Move knowledge base assignment and scope checks into the knowledge package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3463
* [ES-1036]: Log the traceback in every broad except in the rest of framework/ and make the rule blocking by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3378
* [ES-1042]: Keep slide preparation jobs with attachment ingestion by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3464
* [ES-1041]: Move agent and conversation writes into stores and share extension data with readers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3459
* [ES-1034]: Distinguish expired tokens, missing credentials and authentication outages by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3462
* [ES-1040]: Move shared imports out of functions and block unexplained lazy imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3465
* [ES-1094]: Let the macOS preflight find Homebrew's PDF libraries by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3466
* [ES-1034]: Identify artifact and attachment failures by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3469
* [ES-1034]: Distinguish batch, cancellation and approval failures by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3470
* [ES-1034]: Identify agent startup, chat and runtime failures by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3468
* [ES-1034]: Identify model, evaluation and budget errors by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3471
* [ES-1034]: Identify Slack, Teams and tenant setup errors by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3472
* [ES-1040]: Point integration fixtures at the moved imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3474
* [ES-1034]: Identify agent and catalog access errors by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3473
* [ES-1094]: Reserve a free UDP port for checkout counts during preflight by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3475
* [ES-1034]: Block generic API error codes across AgentFlow by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3476
* [ES-1042]: Group conversation reads, replies and title storage by ownership by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3477
* [ES-1042]: Group tenant mappings and scope checks with scope storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3479
* [ES-1042]: Keep artifact storage, review markers and views in the artifacts package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3480
* [ES-1094]: Keep macOS files out of Linux preflight tests and reduce memory use by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3478
* [ES-1042]: Move tenant configuration storage into the settings package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3481
* [ES-1042]: Keep catalog access and resource authoring together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3482
* [ES-1042]: Put approval coordination and statistics in the approvals package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3483
* [ES-1042]: Place goal jobs and follow-up runners with their runtime owners by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3484
* [ES-1042]: Group agent setup, delegated turns and follow-ups with the runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3485
* [ES-1042]: Move the tool catalog service into the tools package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3486
* [ES-1042]: Keep model parameter receipts with the LLM runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3487
* [ES-1094]: Make preflight reject invalid PostgreSQL passwords like CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3488
* [ES-1041]: Share model, usage and tool contracts without loading their services by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3467
* [ES-1041]: Share turn ownership and storage checks across agents and workers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3491
* [ES-1042]: Group outbox registration, recovery and timing with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3489
* fix: close cancelled follow-up streams before releasing their writer by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3386
* [ES-1041]: Separate durable writer checks and agent request inputs from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3492
* [ES-1042]: Group Agent Lab recommendation jobs and resource reads with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3493
* [ES-1042]: Move relationship reads and resource tool requirements into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3495
* [ES-1041]: Separate tenant readiness, artifact writes and prompt settings from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3494
* [ES-1094]: Run database checks in smaller batches and isolate Redis pressure tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3498
* [ES-1042]: Keep prompts, delegation and foreground steps with the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3496
* [ES-1094]: Load the registered suite collection settings from the manifest by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3499
* [ES-1042]: Keep prompt composition estimates with the scheduled worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3502
* [ES-1111]: Auto promote waits for a newer rc instead of failing on a superseded failed cut by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3500
* [ES-1042]: Keep scope configuration overrides with scope storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3503
* [ES-1041]: Separate conversation replay and tenant catalogs from live agent execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3497
* [ES-1041]: Move goal checks and root follow-ups beside the agents that run them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3506
* [ES-1042]: Finish saving partial replies when a stop interrupts the last write by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3505
* [ES-1042]: Keep tool pre-authorization contracts in the approvals package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3504
* [ES-1042]: Group image generation with the tool that selects image models by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3508
* [ES-1042]: Keep speech synthesis with first-party podcast audio by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3509
* [ES-1042]: Keep runtime session issuance with extension request handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3510
* [ES-1042]: Group the Agent Lab API helpers for candidates, comparisons and promotion by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3511
* [ES-1041]: Move conversation events, tool requirements and background notices into their owning packages by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3507
* [ES-1094]: Keep the Bedrock test server isolated from earlier tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3512
* [ES-1041]: Separate model accounting, agent registration and job scheduling from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3514
* [ES-1041]: Separate logging, draft attachments and tenant setup from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3515
* [ES-1042]: Group conversation history, retries and viewer warnings with the chat API by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3513
* [ES-1042]: Keep goal waits, wakes and turn checks with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3517
* [ES-1042]: Group message delivery and retained cancellation with conversation jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3518
* [ES-1042]: Move tool assignments and configuration snapshots into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3519
* Lift four Agent Lab setup limits by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3501
* [ES-1041]: Move database operations into stores and block framework dependency violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3516
* [ES-1042]: Keep approval checks and waits with tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3520
* [ES-1042]: Keep custom artifact prompts with the renderer and draft saves with the API by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3521
* [ES-1042]: Keep agent resource drafts with the configuration code that saves them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3522
* [ES-1090]: Run the installed-runtime check from the commit Release cut and Preview build built by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3524
* [ES-1097]: Speed up checkout checks by seeding one full page of conversations plus one more by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3526
* [ES-1095]: Fail lint when CI checks and the preflight manifest disagree by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3525
* [ES-1042]: Keep execution guards with catalog assignment checks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3527
* [ES-1042]: Put goal continuation jobs with the other goal jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3528
* Release 0.11.0rc2 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3523
* [ES-1042]: Group catalog audit records and origin receipts in the audit package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3529
* Add make release-npm for the SDK and CLI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3421
* [ES-1042]: Keep tenant configuration with its settings store by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3530
* Release PRs merge themselves once the required checks pass by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3531
* [ES-1042]: Move prompt configuration next to prompt blocks and templates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3532
* [ES-1042]: Remove the duplicate ServiceRegistry import from the services package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3533
* [ES-1042]: Keep the provider key reader with the other model provider helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3534
* [ES-1042]: Keep access checks and comparison selection with conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3536
* [ES-1042]: Put the dataset source reader next to the Agent Lab conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3537
* [ES-1042]: Group title and follow-up generation with the agent conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3538
* Auto promote: a soak day needs a passing Dev Next E2E suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3535
* [ES-1081]: Check lifespan worker startup without patching private loops by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3539
* [ES-1042]: Group evaluation writes, reports and skill preview receipts by run by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3540
* [ES-1042]: Group catalog draft and content writes with their resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3541
* [ES-1042]: Keep foreground approval dispatch with tools and check parked waits in conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3542
* Retire the reverted AgentflowDesigner rows and name /agents skip causes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3545
* Bound the user budget baseline read to its period by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3546
* fix(runtime): treat a chat deleted mid-turn as expected when settling and recording metrics by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3544
* [ES-1042]: Bind standalone conversation writers in the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3543
* [ES-1042]: Keep goal persistence and in-session writes together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3547
* [ES-1042]: Keep the settings writer with the settings reader and tenant store by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3548
* [ES-1042]: Keep draft preview results beside the evaluation runs that produce them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3549
* [ES-1042]: Keep Agent Lab rollback with agent configuration writes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3550
* [ES-1042]: Put client request cancellation next to batch subtree cancellation by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3551
* Release 0.12.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3552
* [ES-1042]: Keep agent catalog writes with resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3554
* [ES-1042]: Group chat run orchestration for agents, integrations and Slack by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3555
* [ES-1042]: Retire the Core copy of the SQL validator now owned by Snowflake by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3556
* ES-1113: Fix Claude MCP sign-in with additional CIMD capabilities by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/3553


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.8.0...v0.13.0

## [0.14.0rc1] - 2026-12-16

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.14.0rc1 -->

### What's Changed
#### Other changes
* Release 0.13.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3557
* [ES-1046]: Separate tool execution and progress streaming from Tool by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3558
* [ES-1047]: Split batch storage, MCP catalog updates and artifact stream parsing by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3560
* [ES-1096]: Give the conversation artifact listing test its own catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3562
* [ES-1046]: Separate LiteLLM request preparation, streaming and usage accounting by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3563
* [ES-1046]: Separate tool runner setup and results from batch execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3561
* [ES-1042]: Move tenant model settings and provider resolution into their own package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3559
* [ES-1042]: Let the dead-code checker verify exact file renames by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3566
* [ES-1046]: Separate the agent turn loop from streaming and response handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3565
* [ES-1042]: Move the background goal guard beside the follow-up runners by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3567
* [ES-1042]: Move pending questions into the chat runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3568
* [ES-1042]: Move ownership activation beside the catalog writers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3569
* [ES-1042]: Move the ownership reference query into scoping by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3571
* [ES-1048]: Split long and complex functions and enforce both limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3564
* [ES-1042]: Move resource bindings beside the other scoped stores by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3573
* [ES-1042]: Move effective configuration beside its scoped inputs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3574
* [ES-1042]: Move root-turn transaction guards beside their database authority by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3575
* [ES-1042]: Move approval coordination beside tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3577
* [ES-1042]: Group model request snapshots and replay checks together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3578
* [ES-1042]: Move tenant bucket setup and teardown into storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3579
* [ES-1042]: Move artifact state and approval handling into the artifacts package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3580
* Preserve agent-owned scoped instructions during prompt bootstrap by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3572
* [ES-1096]: Require AgentFlow agents to run preflight before every push by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3581
* Rehearsal: create the tenant bucket from either S3Service path by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3582


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.13.0rc1...v0.14.0rc1

## [0.13.0rc1] - 2026-12-15

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.13.0rc1 -->

### What's Changed
#### Other changes
* [ES-1042]: Keep Agent Lab rollback with agent configuration writes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3550
* [ES-1042]: Put client request cancellation next to batch subtree cancellation by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3551
* Release 0.12.0rc1 by @agentflow-release[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3552
* [ES-1042]: Keep agent catalog writes with resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3554
* [ES-1042]: Group chat run orchestration for agents, integrations and Slack by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3555
* [ES-1042]: Retire the Core copy of the SQL validator now owned by Snowflake by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3556
* ES-1113: Fix Claude MCP sign-in with additional CIMD capabilities by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/3553

### New Contributors
* @agentflow-release[bot] made their first contribution in https://github.com/esconsulting-io/agentflow-legacy/pull/3552

**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.12.0rc1...v0.13.0rc1

## [0.12.0rc1] - 2026-12-15

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.12.0rc1 -->

### What's Changed
#### Other changes
* [ES-1090]: Run the installed-runtime check from the commit Release cut and Preview build built by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3524
* [ES-1097]: Speed up checkout checks by seeding one full page of conversations plus one more by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3526
* [ES-1095]: Fail lint when CI checks and the preflight manifest disagree by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3525
* [ES-1042]: Keep execution guards with catalog assignment checks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3527
* [ES-1042]: Put goal continuation jobs with the other goal jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3528
* Release 0.11.0rc2 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/3523
* [ES-1042]: Group catalog audit records and origin receipts in the audit package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3529
* Add make release-npm for the SDK and CLI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3421
* [ES-1042]: Keep tenant configuration with its settings store by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3530
* Release PRs merge themselves once the required checks pass by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3531
* [ES-1042]: Move prompt configuration next to prompt blocks and templates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3532
* [ES-1042]: Remove the duplicate ServiceRegistry import from the services package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3533
* [ES-1042]: Keep the provider key reader with the other model provider helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3534
* [ES-1042]: Keep access checks and comparison selection with conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3536
* [ES-1042]: Put the dataset source reader next to the Agent Lab conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3537
* [ES-1042]: Group title and follow-up generation with the agent conversation helpers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3538
* Auto promote: a soak day needs a passing Dev Next E2E suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3535
* [ES-1081]: Check lifespan worker startup without patching private loops by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3539
* [ES-1042]: Group evaluation writes, reports and skill preview receipts by run by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3540
* [ES-1042]: Group catalog draft and content writes with their resource assignments by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3541
* [ES-1042]: Keep foreground approval dispatch with tools and check parked waits in conversations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3542
* Retire the reverted AgentflowDesigner rows and name /agents skip causes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3545
* Bound the user budget baseline read to its period by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3546
* fix(runtime): treat a chat deleted mid-turn as expected when settling and recording metrics by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3544
* [ES-1042]: Bind standalone conversation writers in the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3543
* [ES-1042]: Keep goal persistence and in-session writes together by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3547
* [ES-1042]: Keep the settings writer with the settings reader and tenant store by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3548
* [ES-1042]: Keep draft preview results beside the evaluation runs that produce them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3549


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.11.0rc2...v0.12.0rc1

## [0.11.0rc2] - 2026-12-14

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`, `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.
>
> - From `0.11.0.dev2`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0510_drop_lifecycle_flags`.

<!-- Release notes generated using configuration in .github/release.yml at v0.11.0rc2 -->

### What's Changed
#### Other changes
* [ES-1042]: Place goal jobs and follow-up runners with their runtime owners by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3484
* [ES-1042]: Group agent setup, delegated turns and follow-ups with the runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3485
* [ES-1042]: Move the tool catalog service into the tools package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3486
* [ES-1042]: Keep model parameter receipts with the LLM runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3487
* [ES-1094]: Make preflight reject invalid PostgreSQL passwords like CI by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3488
* [ES-1041]: Share model, usage and tool contracts without loading their services by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3467
* [ES-1041]: Share turn ownership and storage checks across agents and workers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3491
* [ES-1042]: Group outbox registration, recovery and timing with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3489
* fix: close cancelled follow-up streams before releasing their writer by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3386
* [ES-1041]: Separate durable writer checks and agent request inputs from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3492
* [ES-1042]: Group Agent Lab recommendation jobs and resource reads with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3493
* [ES-1042]: Move relationship reads and resource tool requirements into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3495
* [ES-1041]: Separate tenant readiness, artifact writes and prompt settings from orchestration by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3494
* [ES-1094]: Run database checks in smaller batches and isolate Redis pressure tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3498
* [ES-1042]: Keep prompts, delegation and foreground steps with the agent runtime by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3496
* [ES-1094]: Load the registered suite collection settings from the manifest by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3499
* [ES-1042]: Keep prompt composition estimates with the scheduled worker by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3502
* [ES-1111]: Auto promote waits for a newer rc instead of failing on a superseded failed cut by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3500
* [ES-1042]: Keep scope configuration overrides with scope storage by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3503
* [ES-1041]: Separate conversation replay and tenant catalogs from live agent execution by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3497
* [ES-1041]: Move goal checks and root follow-ups beside the agents that run them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3506
* [ES-1042]: Finish saving partial replies when a stop interrupts the last write by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3505
* [ES-1042]: Keep tool pre-authorization contracts in the approvals package by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3504
* [ES-1042]: Group image generation with the tool that selects image models by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3508
* [ES-1042]: Keep speech synthesis with first-party podcast audio by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3509
* [ES-1042]: Keep runtime session issuance with extension request handling by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3510
* [ES-1042]: Group the Agent Lab API helpers for candidates, comparisons and promotion by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3511
* [ES-1041]: Move conversation events, tool requirements and background notices into their owning packages by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3507
* [ES-1094]: Keep the Bedrock test server isolated from earlier tests by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3512
* [ES-1041]: Separate model accounting, agent registration and job scheduling from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3514
* [ES-1041]: Separate logging, draft attachments and tenant setup from their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3515
* [ES-1042]: Group conversation history, retries and viewer warnings with the chat API by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3513
* [ES-1042]: Keep goal waits, wakes and turn checks with their callers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3517
* [ES-1042]: Group message delivery and retained cancellation with conversation jobs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3518
* [ES-1042]: Move tool assignments and configuration snapshots into the agent catalog by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3519
* Lift four Agent Lab setup limits by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3501
* [ES-1041]: Move database operations into stores and block framework dependency violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3516
* [ES-1042]: Keep approval checks and waits with tool dispatch by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3520
* [ES-1042]: Keep custom artifact prompts with the renderer and draft saves with the API by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3521
* [ES-1042]: Keep agent resource drafts with the configuration code that saves them by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/3522


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.11.0rc1...v0.11.0rc2

## [0.10.0rc18] - 2026-12-13

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.7.0.dev12`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.7.0.dev13`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.8.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.9.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.9.0.dev3`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.
>
> - From `0.10.0.dev1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0456_evaluation_repetitions`, `0457_memory_controls`, `0460_mcp_timestamptz`, `0463_goal_timestamptz`, `0464_catalog_timestamptz`, `0461_evaluation_timestamptz`, `0479_drop_tenant_labels`, `0477_outbox_claim_state`, `0462_conversation_timestamptz`, `0478_oauth_flow_states`, `0480_drop_legacy_lifecycle_columns`, `0483_drop_tenant_columns`, `0501_sandbox_mode_sugarbun`, `0505_drop_retired_tables`, `0506_bind_mcp_llm_secrets`.

<!-- Release notes generated using configuration in .github/release.yml at v0.10.0rc18 -->

### What's Changed
#### Other changes
* Pin EvalImproverAgent to Claude Opus 5.5 by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/3444


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.10.0rc17...v0.10.0rc18

## [0.9.0rc1] - 2026-12-08

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.9.0rc1 -->

### What's Changed
#### Other changes
* ci(migrations): lock merged migration history in versions.lock (MIG-2, C19) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2927
* Allow complete Bugspray workflow suites to finish by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2837
* Release 0.8.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2934
* Central route authorization policy registry + mutating-route gate (SEC-2, C26) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2931
* Revert the CORE_EVAL_TIMEZONE re-export from framework.evals.reference by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2928
* Make evaluation question set creation idempotent by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2942
* ci: always run CI and quickstart so required checks report on docs-only changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2939
* Rules engine: one runner, one baseline, one file per rule by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2938
* fix(stop): stopping an agent also stops the updates it was in the middle of sending by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2945
* ci(extensions): snapshot the public extension API; examples/docs import public roots only (LAYER-3, C24) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2935
* ci(layering): import contracts with explicit edge baselines (LAYER-1, LAYER-2, OBS-3; C23) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2933
* Delete 23 unused functions, classes and members (ORG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2946
* OBS-1/OBS-2: annotate instead of log-and-reraise in postgresql.py by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2952
* OBS-2: event names for batch, execution and cancellation logs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2955
* rules: QRY-1/3/4 gates on the rules engine (B11) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2930
* feat(config): env-flag registry with remove-by enforcement + generated configuration reference (CFG-1, CFG-4; C28) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2937
* feat(database): runtime nested-lease detector in TenantDatabaseRegistry.session (C21, QRY-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2932
* Aggregate feedback quality over Analytics date bounds by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2960
* feat(database): table lifecycle registry and DATA-7 gate (C20) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2949
* Supervised background workers: supervise + run_per_tenant_poller, while-True ratcheted to 0 in block mode (ASYNC-3, C27) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2954
* Keep Chat available when personal Wiki scope is absent by @AndySwansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2966
* refactor(data): hoist the 36 imports kept lazy for source-patching tests (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2861
* Rules engine stage 3: AF002-AF005, ERR-1 envelope and NEUT-1 gates become rules by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2953
* TEST-4: replace long sleeps and wall-clock asserts with events and ordering by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2947
* C30: hermetic unit and component tiers (pytest-socket, service-free conftest, diff-cover) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2951
* refactor(billing): import get_model_spec at module level in request_price_ceiling (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2961
* OBS-1/OBS-2: annotate instead of log-and-reraise in catalog mixins by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2970
* test(llm): fake LLM protocol tests at the tenant and transport seams (TEST-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2943
* TEST-2: integration prerequisites fail instead of skipping (env-skipif → 0) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2959
* [ES-1002] Export HTML review decks as PDF attachments by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/2759
* Improve KB retrieval concurrency and runtime cleanup by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2985
* Bind eval persistence tests to disposable tenants by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2987


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.8.0rc1...v0.9.0rc1

## [0.8.0rc1] - 2026-12-07

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.8.0rc1 -->

### What's Changed
#### Other changes
* refactor(kb): split update_knowledge_base and create_kb_from_files (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2817
* refactor(services): split evaluation create_run into framework/evals/run_builder (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2918
* Describe every Settings field (CFG-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2915
* Fix red main: record app/auth_failures.py in the ERR-1 ratchet baseline by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2919
* Ratchet: fail when a new file relies on unrecorded move credit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2920
* ERR-5: upload parse bugs are 500; MCP OAuth provider outage is 503 (behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2922
* test: make the durable-dispatch user-auth test wait on the approval event, not a 5 s deadline by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2923
* mutation gate: report the fatal error and crashing thread when a suite crashes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2924
* Release 0.7.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2921
* refactor(app): hoist inline imports to module top (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2863
* refactor(app): move compare-variant turn fan-out out of agent_start_service (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2926
* fix(evals): keep exporting CORE_EVAL_TIMEZONE from framework.evals.reference by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2925


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.7.0rc1...v0.8.0rc1

## [0.7.0rc1] - 2026-12-07

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0446_retire_gpt_image_15`, `0453_resource_author`.
>
> - From `0.6.0rc1`: the previous server does not start on the upgraded schema; applies migrations declared not backward compatible: `0453_resource_author`.

<!-- Release notes generated using configuration in .github/release.yml at v0.7.0rc1 -->

### What's Changed
#### Other changes
* Prevent skill usage drill-ins timing out behind bulk reports by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2774
* Release 0.6.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2773
* Release 0.4.0 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2776
* Avoid response payload reads and broad scans in Usage reporting by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2777
* Read lifetime Usage reports from compact ledger indexes by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2779
* Maintain ledger visibility for lifetime Usage reports by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2780
* Bound lifetime Usage scans and reporting concurrency by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2781
* ci(release): promote a qualified rc to stable automatically by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2782
* fix(usage): preserve native thinking counts and image receipts by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2783
* feat(usage): report estimated prompt composition and snapshot coverage by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2785
* Unify in-chat resource authoring behind one delegated agent by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2786
* Add reviewed drafts for agents, guardrails, and knowledge bases by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2787
* Fix prompt authoring for chat-created agents by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2788
* fix(load): seed and discover the icon image fixture by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2789
* Complete knowledge-base indexing from chat authoring by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2790
* Move ES-internal material out of core (CRD-08, -11, -12, -13) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2793
* Remove a customer name from two migration comments (CRD-17) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2792
* Remove hosted-customer specifics from core tests (CQ-05) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2794
* Remove hosted-customer names from core code, docs and stack E2E config (CRD-10) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2796
* Keep admin KB configuration independent of retrieval selection by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2797
* chore(oss): retire shared-alpha reconciliation evidence from core (CRD-09) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2795
* chore(app): QRY-5 reasons on S608 SQL fragment sites in app/ by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2798
* ci(quality): shrink-only code-quality ratchet (ORG-1, QRY-5, LAYER-1, ASYNC, CFG-1, ERR-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2803
* chore(cq): annotate ASYNC109 false positives in runtime packages (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2800
* fix(services): keep the loop free in S3 upload wait, own the secrets cleanup task (ASYNC-1, ASYNC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2801
* refactor(platform): clear ASYNC lint in platform packages (ASYNC-1, ASYNC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2804
* chore(app): site-specific QRY-5 reasons on usage.py S608 waivers by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2807
* ci(migrations): run the schema drift gate on every PR (MIG-1, roadmap A1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2809
* ci(migrations): lint revisions above 0453 and fix the migration scaffold (MIG-2..5, roadmap A3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2814
* refactor(platform): split four over-complex platform functions (ORG-1, part 1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2815
* chore(lint): enable roadmap A2 ruff rules at zero violations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2813
* Upload changed-line coverage for Bugspray merge risk by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2808
* ci(ratchet): single-site gates for streams, tables, error frames, Redis and asyncio.run (roadmap A4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2816
* refactor(services): bind params and allowlists for SQL text (QRY-5/S608) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2806
* test(scripts): each AF### code is owned by one check script (roadmap A5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2818
* fix(database): behaviour change — hide bound parameters in engine errors and logs (ERR-4) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2820
* refactor(platform): settle S608 in platform packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2810
* ci(neutrality): customer-name gate with an audited allowlist (NEUT-1, roadmap A7) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2823
* fix(docker): behaviour change — production-safe defaults for make start with an explicit dev opt-in (SEC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2824
* refactor(config): read the process environment only through config/ (CFG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2827
* fix(auth): behaviour change — accept only asymmetric JWT algorithms (SEC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2828
* refactor(platform): hoist inline imports in batch, budget, document_parsing (LAYER-1, part 1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2819
* refactor(platform): LAYER-1 hoist function-level imports (part B) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2825
* refactor(platform): split over-complex batch, MCP refresh and Slack turn functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2832
* Clarify shared authoring guidance and evaluate live policy behavior by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2805
* Fix startup and parser-worker import regressions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2841
* ci(ratchet): count noqa waivers and only discarded tasks by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2826
* refactor(data): move blocking file work off async code in data packages (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2822
* refactor(platform): LAYER-1 hoist function-level imports (part C) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2830
* refactor(batch,budget): reduce C901 in processor and funder_rebuild (ORG-1, part 3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2842
* refactor(platform): shorten six long billing, MCP, Slack and integration functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2836
* ci(imports): cold-import gate with a shrink-only import-cycle baseline (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2844
* refactor(data): bind or allowlist every SQL value in data packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2821
* ci(pyright): key the warning baseline by (file, rule, message) so ORG-1 splits pass by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2846
* refactor(platform): shorten vision, custom API and batch recovery long functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2839
* refactor(services): hoist function-level imports that close no cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2829
* refactor(services): split timeline, goal, conversation and fence functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2838
* refactor(services): split cancellation and error-classifier functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2835
* refactor(knowledge): split prepare_render_package into named package-preparation steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2847
* refactor(knowledge): split build_or_load, file source load and search_chunks into named steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2848
* refactor(services): split chat stream and approval gate functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2840
* refactor(services): split follow-up, trace-phase and tenant LLM functions under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2831
* refactor(services): split agent catalog, resource catalog and KB validation under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2833
* refactor(services): split custom artifact, Agent Lab schema and tool re-registration under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2834
* refactor(services): split evaluation run report under ORG-1 limits by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2843
* refactor(knowledge,memory): shorten reranker, multi-KB search, system KB sync and maintenance claim (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2849
* refactor(database): split the last C901 functions in framework/database (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2850
* refactor(knowledge): bring process_file_incrementally under 150 lines (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2852
* refactor(database): bring four long database functions under 150 lines (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2851
* Read closed-day Usage trends from existing cost aggregates by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2853
* chore(cq): annotate S608 false positives in runtime packages (QRY-5) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2799
* refactor(cq): split over-complex artifact validators into named helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2811
* perf(usage): publish weighted durations in existing daily aggregates by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2854
* perf(usage): group conversation and tool activity in fewer reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2855
* refactor(data): hoist function-level imports in data packages (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2845
* ci(imports): cold-import every production module and see prompt discovery's imports (LAYER-2) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2862
* refactor(services): break the goals import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2857
* refactor(services): hoist two cycle-free imports and waive a cross-area cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2856
* refactor(batch): split stale async job recovery into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2864
* refactor(batch): extract create_job_in_session and subtree cancellation helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2866
* refactor(streaming): split SSE stream and normal-buffer processing into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2868
* refactor(prompts): split build_blocks into selection, cache and result helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2876
* refactor(models): move Executable.run setup, cancellation and finalization into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2870
* refactor(mentions): break the mentions package import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2872
* refactor(evals): move the verified metadata egress scope next to attempt verification (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2873
* refactor(batch): split provider batch pricing and batch/submission jobs out of long functions (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2869
* refactor(billing): split provider dispatch admission and usage recording into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2874
* refactor(integrations,attachments): split offer_integrations and ingest_file (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2878
* fix(extensions): behaviour change — reject unauthenticated extension routes at mount (SEC-2, CQ-005) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2881
* refactor(services): break the misc pairs import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2860
* chore(imports): enforce 'framework/app load no bundled content' as a LAYER-2 layer contract by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2884
* refactor(first_party,mcp): split model_council, run_panel_deliberation and update_server (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2875
* chore(ratchet): credit a new file with violations moved out of the rest of its diff by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2882
* refactor(batch): split async-job dispatch, background job lifecycle and KB ingest steps (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2871
* refactor(platform): hoist imports whose cycles are gone and label the lazy facade (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2883
* docs(extensions): extension routers carry HTTP routes only by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2885
* refactor(budget): split funder enrollment, delivery, rebuild and retirement into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2877
* refactor(mcp): break the mcp package import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2886
* refactor(services): break the brand import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2865
* chore(ratchet): CONN-3 gate on HTTP/AWS client construction outside factories by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2892
* chore(schema): gate schema conventions over Base.metadata with a shrink-only baseline (B13, DATA-1..6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2890
* ci(load): gate checkout budgets on pull requests with a serial-only run (CONN-1, A6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2887
* test(config): ratchet Settings field descriptions and SecretStr secrets by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2894
* fix(secrets): no AWS credentials means Secrets Manager is absent, not down by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2897
* refactor(batch): break the processor <-> internal_wake_jobs import cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2889
* chore(gates): error-envelope gate (ERR-1, gate only) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2895
* refactor(models): move Executable.run streaming loop and failure path into phase helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2880
* refactor(services): break the outbox import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2858
* chore(ratchet): OBS-1/OBS-2 logging gates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2893
* refactor(models): drop the unused framework.models lazy facade (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2891
* chore(ratchet): CFG-1 gate on settings-module imports by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2899
* refactor(models): import execution_service at load now that its executable edge is type-only (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2901
* chore(ratchet): ERR-5 broad-catch gates by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2896
* chore(ratchet): ORG-1 function-length measures the body only by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2900
* Quickstart reads platform provider keys from the environment by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2905
* fix(app): move blocking upload file I/O off the event loop (ASYNC-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2802
* refactor(extensions): make the public facade lazy and hoist admitted_runtime_identity's imports (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2902
* refactor(batch): move the subtree-cancellation job runner into its own module (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2904
* ci: no-AWS README quickstart e2e (A6) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2898
* refactor(batch): move parse_metadata_dict to a leaf module and drop completion_callback's lazy import (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2903
* ci: tenant routing context-mode leg (main, nightly, tenant-routing PRs) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2888
* refactor(evals): move the eval environment registry into its own module (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2906
* test: bind the tenant in tests that relied on the TENANT fallback (SEC-3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2907
* chore(decorators): label provider-runtime cold-load waivers accurately (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2908
* refactor(cq): split provider request builders and attachment text search into helpers (ORG-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2812
* refactor(first_party): import the extension loader at load; lazy artifacts facade and content-kind leaf break the cycle (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2909
* refactor(services): break the approvals import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2859
* fix(cold-imports): never preload ddtrace in the process the worker forks from by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2911
* refactor(models): move event models to framework.models.events so executable imports trace_phases at load (LAYER-1) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2912
* chore(ratchet): lock in 19 shrunk baseline entries by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2910
* Type the five plain-str secret settings as SecretStr (behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2914
* refactor(services): break the root-turn/fences import cycle (LAYER-1/PLC0415) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2917
* Report auth-path infrastructure failures as 503, not 401/403 (ERR-5, behaviour change) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2916


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.6.0rc1...v0.7.0rc1

## [0.4.0] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2754


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.3.0rc1...v0.4.0

## [0.6.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.6.0rc1 -->

### What's Changed
#### Other changes
* ci(release): cut a release candidate every weekday and promote it after one working day by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2767
* docs(release): count later dev-next builds that contain an rc toward its soak by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2769
* fix(release): wrap the evidence.py docstring to the 120-character limit by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2771
* Release 0.5.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2770
* Add tenant-managed icon libraries and safe image delivery by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2768


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.5.0rc1...v0.6.0rc1

## [0.5.0rc1] - 2026-12-04

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.4.0rc1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev1`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.
>
> - From `0.5.0.dev2`: applies migrations declared not backward compatible: `0446_retire_gpt_image_15`.

<!-- Release notes generated using configuration in .github/release.yml at v0.5.0rc1 -->

### What's Changed
#### Other changes
* perf(billing): restore legacy continuous drains and idle polling by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2718
* Release 0.4.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2758
* perf(chat): restore live credentials and redaction fast paths by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2725
* Preserve completed runs through transient database admission by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2760
* Retire GPT Image 1.5 and support GPT Image 2.6 by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2761
* Fix embedding cache metric test credentials by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2762
* Persist eval run names and unify reasoning defaults by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2763
* Use agent-owned model and reasoning for delegated calls by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2765
* feat(usage): report skill bundle and file usage by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2766


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.4.0rc1...v0.5.0rc1

## [0.4.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.4.0rc1 -->

### What's Changed
#### Other changes
* fix(load): stop reusing the seed coroutine's name for a cycle step by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2742
* Release 0.3.0rc1 by @github-actions[bot] in https://github.com/esconsulting-io/agentflow-legacy/pull/2747
* fix(mcp): refuse re-importing an imported MCP tool as 409 mcp_tool_already_imported by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2745
* ci(load): fit the CI chat load to the runner and hold chat turns to the CI count by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2741
* ci(stack-e2e): report failing tests and the job link in the Bugspray result by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2746
* e2e: declare changePaths for each Bugspray registered suite by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2748
* ci(registered-suites): make the Bugspray dispatch's non-stack suites run like ci.yml by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2743
* ci: record serial durations as the mean of module-sharded runs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2744
* [ES-998] Stop budget recovery from filling Redis with obsolete receipts by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2706
* perf(chat): restore bounded history and prompt-memory reads by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2719
* perf(billing): restore atomic provider admission preparation by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2722
* [ES-1000] Render agent citations as readable links in Slack by @zero-stroke in https://github.com/esconsulting-io/agentflow-legacy/pull/2752
* perf: remove redundant SQL checkouts from chat turns by @alecjuknievich in https://github.com/esconsulting-io/agentflow-legacy/pull/2750
* fix(release): qualify complete baseline assets after startup enrollment by @jswansburg in https://github.com/esconsulting-io/agentflow-legacy/pull/2754

### New Contributors
* @github-actions[bot] made their first contribution in https://github.com/esconsulting-io/agentflow-legacy/pull/2747

**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.3.0rc1...v0.4.0rc1

## [0.3.0rc1] - 2026-12-03

> **Migration-risky.** Rolling back to an older release after upgrading may not be safe. Roll back by redeploying a version the rehearsal shows still works on this schema, or restore a pre-upgrade backup; never downgrade the database.
>
> - From `0.3.0a211`: applies migrations declared not backward compatible: `0439_remove_mcp_credential_scope_policy`.

<!-- Release notes generated using configuration in .github/release.yml at v0.3.0rc1 -->

### What's Changed
#### Other changes
* docs(release): automatic reference-deployment pin PRs by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2709
* release: rc and stable channels, promotion, Release PRs and manifest v2 (stage 3) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2710
* fix(worker): admit completion batches that carry no operation by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2712
* fix(kb): insert the KB row before uploading its originals on create-from-files by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2713
* test(e2e): stack E2E on main: per-PR lane, release-gate workflow, Bugspray suites, nightly real-provider lane by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2716
* Bump lxml-html-clean to 0.4.7 (CVE-2026-141555) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2729
* ci: fold small policy jobs into lint and test, run 14 database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2715
* ci: run load profiles nightly instead of on PRs, retire shared alpha reconciliation by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2728
* fix(tenants): drop a force-deprovisioned database WITH (FORCE) by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2726
* release-cut: full e2e before tagging, self-derived rehearsal baselines, prominent migration risk by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2717
* chore(bugspray): point suites at every flow their tests exercise by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2731
* ci: run the mutation gate, maintenance model and sandbox smoke only when their code changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2727
* ci: run the safety replay on PRs only when the eval code it replays changes by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2732
* Release rehearsal: upgrade a tenant populated through each baseline's own API by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2734
* test(stack-e2e): fix the real-provider journeys' tool and KB assertions by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2739
* chore(bugspray): declare the runner-local environment the registered-suites policy provides by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2740
* ci(stack-e2e): make Bugspray the only per-PR e2e gate by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2730
* test: move database-free tests to the unit lane and refresh serial durations by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2733
* test: build the session database while pytest collects by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2736
* fix(load): make load profiles green: local stack, real-turn seeding, harness drift, measured budgets by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2714
* ci: trim fixed setup in the database shards by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2735
* ci: shard database tests by whole module so each shard imports only its own by @Ghvstcode in https://github.com/esconsulting-io/agentflow-legacy/pull/2737


**Full Changelog**: https://github.com/esconsulting-io/agentflow-legacy/compare/v0.3.0a216...v0.3.0rc1

