# Tool draft previews

Tenant administrators can review a draft's permissions and explicitly run sample JSON arguments from its Save
panel. The preview executes the saved source in the SugarBun sandbox with a five-second default and a
ten-second maximum. Network access and integration credentials are unavailable, including capabilities declared
by the draft. It neither registers the tool nor changes agent assignments.

Each request has a client-generated identity bound to the reviewed source, arguments and timeout. Recovering a
request reads its existing receipt; it does not execute it again. Reusing that identity with different inputs is
rejected. An interrupted request requires a new explicit sample run. Concurrent samples of the current draft are
rejected, and editing the source while a sample finishes makes that result superseded.

Receipts retain bounded, redacted sample inputs, output or errors, the exact content hash and the permission
review fingerprint. They follow the draft conversation's access and retention rules. The latest completed sample
is also available as untrusted conversation feedback. Compare its content hash with `read_artifact` before using
it to revise the draft; a successful sample does not establish production correctness or permission approval.

This tool preview does not exercise a live integration, migrate saved credentials or make paid model calls.
Network opt-in is not implemented. Do not remove a required capability merely to make a network-free sample pass.

## Validation and saving

Generated chat drafts use the reviewable artifact shape and the shared SugarBun declaration validator. That step does
not query tenant integrations, credentials or readiness. A draft therefore cannot reveal whether a private
integration exists. Editable working artifacts are not proof that the current definition is registrable.

`POST /tools/validate` uses the same request contract and resolved registration as tool creation, including schema
and export-name inference when those optional API fields are omitted. Authorized preview reads current integration
readiness; persistence checks it again in the save transaction. A required declaration cannot be weakened by a later
optional declaration of the same integration. Optional-only dependencies retain their existing behavior.

If readiness changes after review, preview, create, finalization, edit and restore return the same integration field
and reason.
Persisted field errors also retain the preview's first redacted field/message at finalization rather than becoming a
generic draft failure. Rejected saves leave the draft editable and do not create a catalog tool. These checks neither
execute the draft nor approve its permissions.

## Skill draft previews

The skill Save panel offers an optional **Try this skill** section. A tenant administrator who currently edits the
draft selects a saved agent, supplies one to three prompts with expected results and expected skill requests, and
explicitly starts a capped comparison. The panel saves pending edits first. The API rejects a reviewed definition
that differs from the stored draft, and acceptance rechecks the source under its row lock in the existing evaluation
run/job transaction.

Each case compares the saved agent with the same agent carrying the exact draft overlay. The production catalog,
description renderer and `load_skill` loader serve the overlay without registering a skill or changing assignments.
Both lanes and their product judges run in isolated evaluation mode. The shared model cost cap applies to candidate
and judge calls: once their spend reaches it the preview makes no new candidate calls. Calls already in progress
finish and every completed attempt is still judged, which can take spend past the cap. No live-write tool
body is enabled by the preview. Typed agent output remains unrestricted by this feature.

The existing durable evaluation queue owns execution, cancellation and results. A client request UUID binds the
source, cases, selected agent and cap. Retrying that request recovers the same run; changing its inputs is rejected.
Source edits mark earlier results superseded. The source artifact retains a typed receipt containing exact source
identity, bounded redacted results, observed skill requests and separate product-judge answer verdicts. A recorded
request is not proof that loading or subsequent execution succeeded. Failed or undispatched cases retain unknown
request/quality outcomes where appropriate.

Preview runs are excluded from the shared run list. Their candidate/judge conversations, result details, human
reviews and calibration reads require current editor access to the originating draft. Revoking that access also
revokes ordinary direct and list reads of the child conversations. Existing explicit same-tenant administrator
access remains available under its normal policy. Preview authority is excluded from durable runtime snapshots.
The QA page identifies a skill preview and does not offer unsaved configuration promotion, generic paid reruns or
Improve in Lab. Start another capped preview from the draft, or save the skill before evaluating its saved behavior.

`tests/integration/test_skill_draft_preview_api.py` exercises the public API, real PostgreSQL/Redis queue, worker,
production loader and durable receipts with only provider SDK responses substituted. It covers atomic rollback,
concurrent request recovery, source conflict, cancellation, budget refusal and access revocation. The runtime
regression in `tests/integration/test_skill_draft_preview.py` also checks changed-source prompt isolation and
unchanged saved catalog state. These local checks establish execution and access contracts; no paid provider or
hosted quality claim follows from synthetic answers.
