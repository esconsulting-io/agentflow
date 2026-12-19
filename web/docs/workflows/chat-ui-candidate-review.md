# Chat integration candidate

Unpublished package snapshot for the authorized merge of Acorn PR #485 and app PR #79. Registry publication is separate.

## Exact source and ownership

Acorn worktree `/Users/andyswansburg/.codex/worktrees/acorn-chat-integration-20261118`, branch `andy-codex/acorn-chat-integration-20261118`, has review tip and archive producer `63df19cca5c39657cddd0d2b42b24225785e27b3` in [PR #485](https://github.com/esconsulting-io/agentflow-ui-neutral/pull/485). App worktree `/Users/andyswansburg/.codex/worktrees/chat-ui-replay-20261118` uses branch `andy-codex/chat-ui-replay-20261118`. Reconciled main bases are Acorn `c0ef8099` (0.86.2, persistent disabled descriptions and opt-in layout transitions) and app `bc998ed` (settings sections, MCP add flow and progressive knowledge-base creation).

The exact archive producer is the reviewed Acorn tip. Both native RTL editor fixes ship in source. The app residual retains main's Collection/DataTable, Menu, table, modal and tooltip compatibility behavior.

Acorn merges finished `c5316dc7` once. Its reference and PR #430 remain untouched. Four original audit files remain byte-identical, preserving the original 43 roles, later message owners and 37 artifact body/workflow mappings. Main's icons, typography, layout, lint and release tooling are retained. Public `mountChatWorkflow` and its five design answers live in Acorn `context/chat-workflow-integration.md`; renderer/Collection/native follow-up is documented in `context/chat-artifact-integration-follow-up.md`. Both have actual consumers.

## Chat and the Artifacts bridge

General Chat uses `/chat/conversations`; `/chat` remains existing tool authoring with its prefill, return and guards. Explicit replay supports native send/stream/Stop/Retry, local file metadata, ordinary ToolCalls/called agents, actual Plan inspection, New conversation and retained drafts/focus/reading points. ConversationList owns replay selection/running indicators; MessageScroller is the sole vertical transcript owner. SplitLayout/Panel own artifact placement and narrow expansion.

The SDK-free Artifacts bridge is implemented in `src/lib/chat-artifact-authoring.ts` and `src/components/chat/ArtifactAuthoringChat.vue`, selected within the same ChatWorkspace. The canonical `artifact-authoring.ts` host supplies normalized send/read/save/finalize/assign/record/return callbacks. The Artifacts owner owns actual SDK/domain recovery; the root coordinator owns adapter injection, shared-shell/context/client/exit gates and dependencies. No SDK runtime imports or direct service calls were added to this UI branch. Shared-root SDK 2.2.23 is independent of this branch's unchanged alpha pin.

One accepted intent seeds native Composer once using `intent.id`. Selection hydrates the exact conversation/attempt/occurrence; pending/error reads clear stale bodies and expose same-ID Retry. Separate stream/selection/context generations fence late results. Accepted previews stay separate from literal buffers. Normalized save outcomes replace accepted source; explicit conflict/unknown actions read back without replay. Pending mutations and unknown outcomes block leaving; known dirty edits offer Keep/Discard. Discarded streams abort and become cancelled. Reload resets this in-memory UI without resending a seed.

Finalized occurrences remain Saved without a type ID. Malformed/null drafts have no editor but may attempt authorized server finalization. Confirmed finalization separately assigns to MainAgent, records and returns through the captured host. The domain host owns uncertain-write journals and authoritative reconciliation.

Root injection contract:

```ts
createChatArtifactAuthoring({
  currentContextKey: () => artifactsContextKey(activeContext),
  acceptLaunch: id => artifactsWorkspace.value?.acceptAuthoringLaunch(id) ?? false,
  navigateToChat: () => navigateTo('/chat/conversations', false),
});
```

Supply `.bridge` to ArtifactsWorkspace and the controller as ChatWorkspace's `artifactAuthoring` prop. Subscribe for guard reactivity; use `contextBlocked`, `requiresLeaveGuard`, `requestWorkspaceLeave`, `retireContext` and `dispose`. Confirmed host return bypasses its own pending-action guard. Selective handoff excludes shell files, manifests and SDK pins.

## Packages and reproduction

Five official archives, SHA-256/payload identities and two residual patches are recorded in `chat-ui-package-candidate.json`. Manifests follow main at 0.86.2; registry 0.86.2 does not contain Chat. The producer forces fresh TypeScript project emit before canonical build/packing and strict hash verification. The canonical packer normalizes archive metadata. Elements retains Collection/DataTable composition, request-mode keyboard rows, row actions/captions, table presentation, confirmation focus, retained closed-dialog handling and tooltip refinements. The shared source/example textareas use LTR code direction while labels/help follow their RTL host. Tokens retain main's lighter input borders and the approved primary color. Vue/lint patches remain unnecessary. Native source supplies form blur retention, deferred DataTable resize measurement, persistent disabled descriptions and opt-in layout transitions. `chat-ui-candidate-file-equivalence.json` records historical evidence for the superseded 4ca91ee9 snapshot.

With Node 24.15.0 and pnpm 10.32.1, from this app worktree:

```sh
ACORN_UI_DIR=/Users/andyswansburg/.codex/worktrees/acorn-chat-integration-20261118 node scripts/prepare-acorn-chat-candidate.mjs
pnpm install --frozen-lockfile
AGENTFLOW_REPLAY_PREVIEW=true AGENTFLOW_LOCAL_TEST_PORT=5198 pnpm exec vite --force --config tests/browser/vite.config.ts
```

Real app replay: `http://127.0.0.1:5198/chat/conversations`. Native bridge boundary probe, when the test Vite config runs on 5199: `http://127.0.0.1:5199/tests/browser/probes/artifact-authoring.html`. Its explicit in-memory host is not SDK generation evidence. These servers load neither Wrangler secrets nor environment files. Archives are ignored; clean checkouts must prepare them before install. Ordinary frontend and boundary PR jobs now prepare the recorded private source before locked installation using the configured read-only repository token. The Acorn consumer-integration workflow also prepares selected source for remote testing.

## Verification and limits

- Merge validation at source `63df19cc`: full `ci:quick` passes, including 456 files, 2,516 passed tests and one skipped; documentation checks 1,091 files with zero errors/warnings and 12 hints. The exact five archives reproduce with strict hash verification. Updated app locked installation, 600 units, build/typecheck and lint pass. All 63 selected browser cases have passing evidence: 54 passed initially; nine stale Disclosure selectors were corrected and all 11 settings cases passed on recheck. Source browser checks cover 61 distinct cases, with four cold static-server load failures passing on an isolated recheck. Hosted checks are recorded on the PRs.
- Runtime source `2294280` passes full `ci:quick`. Producer `4ca91ee9` adds a hosted-base documentation correction; source review `395c7200` also fixes literal editor direction, verified by build, three workflow units and a real RTL browser/caret case. Full runtime check: 454 files, 2,511 passed, one skipped; build/type/bindings, strict Vue declarations, lint, exports, dependency and design gates pass.
- Focused source: 57 parser/preview/Collection/form/DataTable checks, 24 Chromium renderer/Collection/form cases and 16 compatibility/feedback checks pass. Real pointer host-error retention and all 17 basic A2MDX roles are covered.
- Docs build 554 pages and check 1,090 files: zero errors/warnings, 12 hints.
- Installed isolated app: build/type/lint and 599 units pass. Eight controller and eight native/Vue bridge browser boundary cases pass. Final latest-main verification passes 50 browser cases across Chat, artifact authoring, Integrations, conditional Panel footers, disabled descriptions, closed dialogs and existing `/chat` authoring. An earlier 32-case replay/MCP/authoring sweep also passed.
- Root independently audited/adopted exact archives/residuals, preserving SDK 2.2.23; its current build/type and 395 units passed. Artifacts completed final integrated acceptance: 97/97 checks covering all 81 primary behaviors plus supporting SDK, resize and shipped-demo cases. Exact Back-navigation resize and RTL editor failures are red-to-green, without suppressed errors. Connected Auth0/Core acceptance is not claimed.

The earlier 237-case source/installed sweep had 236 passes and one keyboard-tooltip fixture failure; the corrected fixture and all 33 Tooltip cases passed. Earlier source-wide timeouts are superseded by current `ci:quick`. Fresh remote PR checks, broader app/catalog coverage and connected environment acceptance remain separate evidence. This branch does not claim connected authorization, persistence or completion of all 37 app artifact registrations. Existing Behavior IDs were not promoted by the bridge probe.

Hosted Bugspray tools required by `.agents/skills/review-ui-before-push/SKILL.md` are unavailable. Hosted selection/verdict remains unverified; independent lint and rendered browser evidence are reported separately.
