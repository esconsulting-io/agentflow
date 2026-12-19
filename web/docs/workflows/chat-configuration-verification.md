# Chat Configuration verification

The [execution plan](chat-configuration-execution-plan.md) records the source pins, mounted controls, settings ownership and behavior map. The [behavior registry](../behaviors.json) adds `CHAT-CONFIG-01` and eight Behavior IDs. Their connected and manual acceptance statuses remain pending. The original registry entries retain their definitions and status values.

## Test-first evidence

The browser tests run the real app, Auth0 SPA SDK and installed AgentFlow SDK against synthetic Auth0 and Core HTTP responses. The fixture persists writes independently and can inject revoked access, service failures, old responses and lost replies.

| Stage | Evidence |
| --- | --- |
| Initial baseline, six tests | All six failed at missing UI. The preview lacked a Chat Configuration link, and the live route never reached its settings surface after the test sign-in. |
| Deep-link and delayed scope baseline, two tests | Both failed. The callback discarded the direct Chat Configuration path, and there was no hierarchy settings region. |
| Shared-ownership baseline, two tests | Both failed against the first implementation. A valid authenticated tenant response with null `user_id` had no editable admin state or read-only member state. |
| Final local browser run | 11 Chat Configuration cases, 34 regression cases and one local UI review case passed. The regression files cover Agents SDK, live Chat, workspace scopes, Auth0 security and standalone tenant access. Every run used Node 24.15.0 and `AGENTFLOW_LOCAL_TEST_PORT=5811`. |
| Final local unit, lint and build | 1,019 unit cases passed, including five focused Chat Configuration cases. ESLint, Stylelint, Vue typecheck and the worker/client build passed. The build reported the existing large-chunk warning. |

Browser and unit entry points are `tests/browser/chat-configuration.spec.ts` and `tests/chat-configuration.test.ts`. Baseline logs are `/tmp/agentflow-chat-config-red.log`, `/tmp/agentflow-chat-config-red-scope.log` and `/tmp/agentflow-chat-config-red-shared.log`. Final logs share the `/tmp/agentflow-chat-config-signoff-` prefix.

| Behavior ID | Observed browser workflows |
| --- | --- |
| `chat.configuration.open` | Keyboard entry through the area link, focused heading, direct-link restoration after synthetic sign-in, then independent Agents and Chat navigation. |
| `chat.configuration.preferences.save` | Personal and tenant modes, positive integer validation with focus, isolated field patch, write followed by GET, and saved values after reload. |
| `chat.configuration.experience.save` | Explicitly eligible agent choices, personal appearance preset, retained selected values on reload and clear of both settings. |
| `chat.configuration.identity.override` | MainAgent appears with its stock name. Setting and resetting through the tenant identity endpoint confirms its exact target ID and server value. |
| `chat.configuration.helpers.assign` | Automatic resolves through model metadata. An eligible JSON-capable choice pins the helper. Off stores null. Returning to Automatic removes the helper entry and preserves another helper. |
| `chat.configuration.scope.inspect` | A validated nested workspace shows its local title interval and parent streaming override. Canonical path travels in the read body. Invalid direct links stop before preferences requests. |
| `chat.configuration.access.denied` | An authorized tenant member sees their own settings without a tenant agent catalog and can save personal values. Shared tenant values are read-only for the member. An SDK unit test confirms that role loss prevents dispatch. A synthetic 403 preserves the server value and leaves the local draft available. |
| `chat.configuration.mutation.recover` | A committed patch with a lost reply reconciles through GET without mutation replay. A failed load renders Retry. Changing scope through the shell while an old response is pending leaves only the active scope visible. |

## Local screen review

The repository `review-ui-before-push` workflow used `agentflow-standalone` project detection and the live read-only rule listing for `acorn-ui` and `agentflow-standalone-app`. `describe-ui-change.mjs` detected form, settings and detail surfaces and Acorn lint 0.87.0. Hosted rule selection and scoring persist a trace, so the no-hosted-writes constraint limited this review to local evidence. A hosted trace and Clef verdict remain open.

- **Lint.** Acorn and standalone lint checks passed via `pnpm lint`. The change uses shipped Buttons, Switches, Inputs, Selects and FormFields. Local CSS handles wrapping and action spacing with the Acorn scale.
- **Probes.** Canonical `no-horizontal-overflow` recorded no horizontal scrolling at 360 px (Acorn rule revision `7de4c68e-4c9d-4f28-8849-847f50a1efd1`). Canonical `disabled-when-unavailable` showed an enabled Save becoming disabled after the last draft difference was cleared. Keyboard focus was visible, Enter opened the helper selector and Escape returned focus to its trigger. Invalid title input received focus and had a visible field error. The short viewport allowed reaching the last helper control. A browser test covered failed-load feedback and recovery.
- **Copy.** Scope copy identifies the affected personal or tenant audience. Action labels identify each save target and the retry action names the next step. The rendered review spotted repetitive switch help. The final copy uses the timeline scope and model availability details, and removes the redundant follow-up help. This is an agent review rather than a scored judge result.
- **Composition.** The shell owns page chrome and scrolling. Acorn ContentSections supply responsive layout. Preference and identity drafts use separate vertical forms because they commit to different owners. The single-form reading of `composition/config-pages-use-stacked-fields` (revision `0d06b607-2ce2-4090-ba44-eedbd7659cbc`) remains a design exception. Hierarchy provenance is rendered as read-only facts. Row activation, table layout and destructive confirmations are outside this surface. The display name reset clears an override and reveals its known default.

Local review artifacts are `/tmp/agentflow-chat-configuration-review/desktop.png`, `/tmp/agentflow-chat-configuration-review/phone.png`, `/tmp/agentflow-chat-configuration-review/phone-helper.png` and `/tmp/agentflow-chat-configuration-review/observations.json`.

## Connected evidence and limits

A deployment of this commit and approved non-production Auth0 access are required to verify selected tenant identity, the installed ownership-mode flag and roles, real persistence, hierarchy provenance, and Chat runtime consumption. Use a personal-mode tenant and a shared-mode tenant, an admin and a member, and a nested scope with a parent override. This task authorized synthetic verification and a local commit.

The hierarchy inspector uses the supported effective-config read. Existing whole-document override PUT semantics lack a Chat Configuration field-level concurrency contract. The two mounted source screens write personal or tenant preferences, so hierarchy values are read-only here. The member entry has no verified scoped agent catalog on this route, so agent selection is unavailable there and an existing personal selection can still be cleared. Core’s full reset covers preferences outside Chat Configuration, so this screen exposes individual clears and the MainAgent reset. The helper API uses whole-map replacement. The adapter preserves other observed entries, serializes same-owner writes in the session and confirms the requested assignment through a fresh read. Cross-session compare-and-swap is unavailable.

## Chat runtime follow-up

The browser regressions failed on the initial build after confirmed settings saves. They now verify that a new Chat uses the personal or shared default and that a nested workspace uses the default inherited from its parent. The inherited leaf and source must match the verified workspace. An explicit clear restores the ordinary eligible fallback. In either ownership mode, Chat selects only a chat root returned by the current workspace catalog. Existing conversation identity and access levels still come from Core. Shared settings bind the existing session to the authenticated token actor across renewal, and shared users without an explicit conversation access level cannot send.

The runtime change covers default-agent selection and session compatibility. It adds no rendering of raw background CSS or private reasoning. The browser tests distinguish these results from title-refresh timing, helper model execution, and the other preference effects that need their own acceptance checks.

All three new browser scenarios passed after the fix. The combined Chat and Chat Configuration run passed 25 cases. The full unit suite passed 1,021 cases, including token renewal and actor fencing, verified scope ancestry, and explicit clear. Typecheck, build, ESLint and Stylelint passed. Bugspray trace `trc_a9d71ed6fe9a40779dabf45ee07c4012` records the 360 px overflow pass and the remaining unverified checks, including two rules that require a newer Acorn lint package.
