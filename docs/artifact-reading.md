# Reading saved artifacts for revision

`read_artifact` reads the exact saved content of an artifact in the calling conversation. It supports every artifact
type because it pages the content's JSON representation, rather than applying a type-specific summary or renderer.
The tenant-scoped artifact service performs one read per page; the tool does not write or initialize artifacts.
Pages and hashes use the framework's canonical JSON representation, with sorted keys and compact separators.

For a focused edit, select the relevant field with `read_artifact(path="/content")` (JSON Pointer), decode the
returned JSON once, and use `update_artifact` with its exact ID and `expected_content_hash`. Supply exactly one of:

- `patch={"format":"text","operations":[{"path":"/content","old_text":"unique passage","new_text":"replacement"}]}`
- `patch={"format":"json_patch","operations":[{"op":"replace","path":"/title","value":"Revised title"}]}`
- Complete `content` for an intentional rewrite, after reading every page.

Text matches must be unique and exact, including whitespace and Unicode. An empty replacement deletes the matched
passage. No fuzzy matching, first-match guessing or automatic rebase occurs. Operations are applied in order to an
isolated candidate; failure rejects the entire batch. The complete candidate still passes the existing schema,
asset authorization, and protected-action checks before one conditional save. JSON Patch includes all RFC 6902
operations; `from`, `test`, root replacements and nested paths address only editable content. Server-managed fields
are absent from the editable projection and remain owned by the service. Tests compare JSON numbers numerically
(1 equals 1.0) and keep booleans distinct, including inside containers.
To bound repeated copy amplification, intermediate candidates may not exceed the larger of 2 MB or twice the
original JSON byte size. Exceeding that staging budget rejects the batch; it does not truncate or partially save.

The tool checks the current conversation, assigned authored-artifact catalog, signed resource policy, and type
validation. Under the artifact row lock it compares the whole saved hash before replacing anything. The hash covers
the full saved document even when reading one field; a concurrent change anywhere requires a fresh read. A stale
snapshot fails without saving or publishing a panel update.

Only a successful persistence result produces `saved=true`, the saved content hash, and the artifact ID. The same
saved snapshot is sent to an open artifact panel. An `<artifact ref="art_..." />` only presents existing content and
cannot save a revision. `update_artifact` is the only revision path: an inline artifact tag carrying `id` or
`supersedes` is rejected with validation feedback naming `update_artifact`. Once an artifact reaches a state its type
lists in `review_resolves_on` (for example a sent `draft_email`), every content write is refused with
`ArtifactContentLocked`; author a new artifact instead. History replay elides the `content` and `patch` arguments of
review, edit and legacy creation calls, naming the artifact instead.

`read_artifact(artifact_id="art_...")` returns the whole saved editable content in one call:

| Field | Meaning |
| --- | --- |
| `artifact_id`, `artifact_type` | Exact identity of the saved artifact |
| `content_hash` | SHA-256 of the complete, canonical JSON content |
| `path` | Selected JSON Pointer within editable content; empty string selects the full projection |
| `content` | The selected JSON value |

The generic tool-result bounding fits an oversized result to the model's budget and pages the remainder through
`get_cached_result`. Do not reconstruct unseen content from a summary. `ArtifactNotFound` covers both missing artifacts
and artifacts in another conversation.

The existing `get_cached_result` complete-result contract is unchanged. It still rejects values that cannot fit in
one tool-history result. For a large saved artifact, use `read_artifact` instead of replaying its creation or rebuilding
it from a preview. The reader is a bundled default for normal agents and ResourceAuthorAgent, and a recommendation
for new agents; explicit tenant tool choices remain authoritative.



Revision coverage in `tests/unit/tools/test_update_artifact.py` rejects read-only conversation access,
cross-conversation IDs, unassigned or policy-excluded types, internal/tool-owned artifacts, and stale snapshots.
`tests/unit/framework/test_artifact_state_updates.py` protects server-managed fields under the row lock.
`tests/integration/test_artifact_revision_conflict.py` proves against PostgreSQL that two writers of one snapshot
commit exactly one revision, and that a JSON boolean-to-number change is saved rather than treated as unchanged.

Local live QA on 2026-10-15 used natural requests with Gemini 3.5 Flash: a saved custom Timeline was revised,
cleared, and restored with exact Unicode and line breaks; a built-in Report title changed while its saved Markdown
body remained identical. All four writes returned `saved=true` and refreshed the open panel. These checks cover
those specific authoring/editing paths, not every artifact family. Initial Report creation removed a final newline;
the later title-only revision preserved the saved body exactly. Copied history metadata in model replies remains
a separate presentation issue in the original QA conversation.

Model requests now project assistant presentation markers to exact artifact references and put their historical
type/status/renderability/failure facts in a separate system context after the stable system prefix. This keeps
diagnostics out of assistant reply examples without losing failure context or editing the saved transcript.
Literal Markdown code examples and user messages remain unchanged. The model-request regression in
`tests/unit/framework/test_agent_call_overrides.py` verifies that boundary and retains the original agent instructions.
This prevents new projected diagnostic prose; it does not remove diagnostic text already copied into older replies.

## Generated output validation and recovery

Artifact XML is validated before terminal content is committed. A rejected generation is private feedback to the
owning agent, including bounded validation locations/messages and the rejected draft. It is not ordinary assistant
text. The agent may correct generated output twice per run; artifact and native response-format corrections share
that limit. These bounded corrections reuse an unproductive turn slot, including a request with a one-turn budget.
Forced final responses retain the same correction limit. Existing tool-call failures continue through the normal
tool-result feedback loop, including repeated-identical-call prevention.

When a streaming artifact fails validation, its partial row reaches a terminal state and feedback names its exact
server-issued ID so the correction can revise that instance. Existing valid revision content stays available.
Neither validation feedback nor a failed attempt's trailing success claim is published. Retry exhaustion produces
one classified failure. Validation-service outages and unexpected processing exceptions use the structured failure
path; they do not replay raw XML or exception text into the assistant answer. The original failure remains available
in diagnostic logs/traces. Unknown root failures receive a controlled message and request reference; chat rendering
and error-detail views do not display raw exception diagnostics.

The shared SSE/non-stream public projection also controls unclassified error events, including failures from
tools and sub-agents. Internal events retain actionable tool diagnostics for the parent agent; public unknown
failures expose a controlled message, stable error type, and request ID without nested exception details.
Existing classifications derived from provider exception context remain authoritative. Last-resort SSE failures
use the same classifier, and client stream-processing failures log their cause while displaying controlled wording.


## Saved revisions in normal chat and reconnects

`update_artifact` publishes a saved `artifact_result_delta` with the artifact's `updated_at` revision after
persistence. `TimelineBuilder` retains that versioned snapshot alongside the completed tool response, so a fast
edit cannot disappear between conversation-stream polls. Transient tool progress and unversioned partial output
are not retained after completion.

The SPA applies these snapshots from both `conversation_snapshot` and `conversation_update` messages to its existing
artifact cache. It checks the owning conversation and artifact type, rejects older revisions, and ignores repeated
versions. A snapshot does not discover or present an artifact: the normal artifact reference still owns that flow.
This path performs no additional database queries or browser fetches. It carries the saved content already produced
by the tool rather than asking each open panel to poll.

Regression coverage spans `tests/component/endpoints/test_conversation_timeline_interleaving_contract.py` and the
SPA's `store/modules/__tests__/conversations.spec.ts`: completed edits retain the saved snapshot, both stream paths
update a loaded artifact, and reconnect replay cannot regress content or cross a conversation boundary.

## Display, downloads and review

For inline visuals and panels, load the assigned specification and emit the content tag. AgentFlow validates,
saves and presents the result. If the tag is unavailable, the agent receives feedback before the answer is
published. Custom renderers use the supplied data. Their examples illustrate the expected shape.

Edits, view controls, exports and reviews use the run's catalog, including types supplied by an assigned skill.
An explicit scope can narrow the catalog. Conversation permissions and signed policy still apply.

For a download, call `save_as_file` with the format and either new XML in `content` or an existing `ref`.
Present the returned `display` tag once. For new XML, use `source_artifact_id` to edit the original later.
The downloaded file remains a snapshot. For attachments, use `file_id` and `name`.

For a goal review, pass draft XML in `content` or an existing `artifact_id` to `wait_for_artifact_response`.
Present the returned reference once. Strict JSON runs return references only in fields declared by the caller.
JSON fields never trigger implicit writes.

Creation shares streamed-content preparation, including generated-tool validation and outbound draft attachment
resolution. A draft may attach a saved report using `{art_id, format}` directly; the server resolves it in the owning
conversation before saving the draft. At most 100 attachments are accepted, with the bound checked before I/O.
Unknown custom types do not acquire attachment semantics merely by using an `attachments` data field.
