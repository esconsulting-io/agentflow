# Environment-owned eval simulation

Core's dispatcher owns interaction matching, argument filtering, conversation
isolation and PostgreSQL session persistence. It does not assign tools or grant
business egress. Environment simulation is a synchronous, pure contribution
through `EvalEnvironmentContribution`, exported from `agentflow_core.extensions`.

New registrations should set `interaction_mode="generic_v1"`. With no handler,
matched results and declared `data_updates` are used as written. Tool names such
as `create_tasks` do not activate special behavior, and unmatched reads do not
gain synthetic CRM results. The bundled `tool_selection` environment uses this
mode. Existing `generic` and `demo` registrations retain their historical mode
until their replayable sessions are inventoried.

An environment that needs computed fixture results can supply
`interaction_handler(request) -> EvalEnvironmentInteractionOutcome | None` with
`generic_v1`. The typed request contains the tool arguments, matched access and
result/update template, initial state and current session state. Treat these
maps as read-only. Return a result and new state updates; perform no database,
network or provider I/O in the handler. The dispatcher retains the transaction
and applies returned updates only for a matched write. A read cannot return
state mutations. A write with no supported update is refused. Returning `None`
uses the generic fixture result, or the ordinary mismatch error for an unmatched
call. Unknown tools still cannot reach the handler through the dispatcher.

This lets customer extensions own CRM/task/calendar result shapes without
teaching the generic matcher those tool names. The boundary follows the typed
interaction request/outcome design proposed in upstream PR #1200, adapted to
the current environment API; it does not change the older fixture-set API or
adopt that PR's unrelated removals.

## Retained compatibility

Existing source registrations default to `legacy_demo_v1`, for both file format
versions 1 and 2. Its task create/update/delete state, calendar and record write
echoes, account lookup fallback, synthetic actor defaults and judge identifier
aliases live in the explicit demo simulation owner. Generic mode does not run
them. Existing public dispatcher errors remain importable from their original
module. Fixture JSON, session rows and legacy file fingerprints are unchanged.

The default is intentional compatibility for external packs and persisted
sessions, not an assertion that those packs have migrated. No actual fleet
inventory or consumer pin change is claimed. Remove the legacy owner only after
every concrete consumer opts into a qualified environment-owned handler or
demonstrates it needs no simulation, and all retained/replayable sessions have
a compatible reader. Do not remove or reset historical state to meet that gate.

Generic-mode session fingerprints include the named `generic_v1` policy marker.
Changing an existing registration from legacy to generic refuses reuse of an
old conversation's session; begin a new eval conversation while retaining the
old session/evidence. Custom handler changes must preserve the named contract
for retained sessions, or use a separately versioned environment registration.
Rollback must understand the selected contribution fields and retained modes;
do not silently load a generic environment through an older implicit simulator.

## Request identity boundary

The internal chat and goal-turn adapters validate the registered environment and
bind its delegated eval actor after checking machine-eval authority. The chat
adapter uses that same actor for its saved experiment lookup and execution,
while preserving the credential identity, scopes and tenant. Ordinary chat and
dev authentication do not reinterpret an eval header or rewrite the principal.
The shared executor still carries the explicit fixture context needed by tools
and delegated work; it does not invent an eval identity.

Current runners seed durable goals through `POST /internal/evals/conversations/{conversation_id}/goal`.
This route requires conversation access, machine-eval authority and a registered environment. The public
goal route still accepts the machine-only header for previously installed runners. Both routes execute the
same goal creation and follow-up operation.

The focused PostgreSQL proof reopens a previously persisted legacy fingerprint
and task, checks new writes/reads and account fallback, verifies generic fixture
results are untouched, and exercises a custom handler with transaction rollback
on an illegal read mutation. The existing ordered-fixture, lookup, extension
runner and judge-context cases protect their established contracts. The
tool-selection replay remains a scripted offline mechanics proof rather than
evidence of live model quality.
