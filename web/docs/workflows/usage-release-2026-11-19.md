# Usage ES dev release — November 19, 2026

The user authorized deploying Usage to the approved non-production environment and verifying it on the hosted app. This release candidate adds the five native Acorn Usage sections and read-only SDK metrics/tool metadata integration to current main, preserving the deployed authentication, tenant switching, agent scenes, Tools, Model Access, Knowledge Bases and settings work.

## Candidate provenance

- Base: `bc998ed7d91d7e8fb4a414b3a9271a2abd3a171a` (successful ES dev deployment run 44512697494).
- Integrated subsequent main `779035e228ef0e8c95c444daddc60415e3141f4f` (approved Agent Config/model-settings release) before publication; no conflicts.
- Integrated main `5d8b17f082570a78b7820aa190b78b0f92d85852` (Chat replay/artifact bridge), preserving both Chat and Usage callback routes. Its exact Acorn candidate archives remain pinned to source `63df19cca5c39657cddd0d2b42b24225785e27b3` with the approved archive hashes.
- Isolated branch: `andy-codex/usage-release-20261119`; the shared prototype checkout is preserved.
- Target: `https://standalone-dev.useagentflow.co`, Worker `agentflow-standalone-app-es-dev`, existing `es-dev` GitHub environment and deployment workflow.
- Dependencies remain exactly current main: the approved unpublished Acorn 0.86.2 candidate and SDK `2.2.41-alpha.43356182732.1`. No package, lockfile, runtime binding, infrastructure or Auth0 configuration change is included.

Main's Chat release selected local Acorn archives but omitted their preparation from the dev deployment workflow; its deployment run 44535284780 failed at dependency installation before changing the Worker. This release adds the existing, hash-verified `prepare-acorn-candidate` action to the same point in the deployment workflow as the existing frontend/boundary checks, using the existing read-only repository and package secrets. Deployment YAML syntax, step order and secret references were checked locally.

Usage now mounts through the accepted authenticated workspace and survives the current hosted host's A/B/A tenant-client replacement. Its stable root operation session is retired only by the existing session owner, including standalone sign-out. The authentication callback allowlist retains the Usage deep link. Prototype and live repositories stay separate. The SDK adapter validates raw metric coverage and range, verifies current server identity and canonical scope, and guards stale and cached data by owner. Metrics and tool metadata are read-only.

## Pre-release verification

- **73 Usage browser cases passed**, including all UP01–UP07 behavior tests, the confirmed-zero regression and five SDK integration cases. The new hosted tenant-switching case verifies A/B/A against the real app/SDK with only external Auth0/Core HTTP fixtures.
- **39 affected-app browser regressions passed** across Cost entry/standalone, tenant access, content geometry and agent SDK entry.
- After integrating that newer main, **12 SDK/Agent Config model-setting browser cases passed** and unit/build/lint gates passed again.
- **601 unit tests passed**, production build passed, full Acorn/standalone ESLint and Stylelint passed, lint-rule tests passed, and scene coverage reported no missing, duplicated, misplaced, skipped or foreign behaviors.
- On the final combined Chat/Usage candidate, **614 unit tests**, production build and full ESLint/Stylelint passed. **97 browser cases passed** across all Usage behaviors/SDK cases, Chat replay/artifact authoring, Cost standalone and tenant access. Three chart-keyboard tests now wait for the native chart's SVG before pressing Home; their announcements and focus assertions remain unchanged.
- Actual native renders were inspected at 1440×1000 and 390×844. Both measured narrow page widths at 390px with no page errors. [Latency desktop](assets/usage-release-2026-11-19/latency-wide.png) and [breakdowns at phone width](assets/usage-release-2026-11-19/entities-narrow.png) use fictitious preview data only.

These local tests and renders do not assert hosted acceptance. Hosted authentication, real range/tab reads, tenant separation and navigation are the post-release checks.

## Required UI review

Ran `.agents/skills/review-ui-before-push/SKILL.md` for `/configuration/usage`, main file `src/components/usage/UsageWorkspace.vue`, using linked Bugspray project `agentflow-standalone`. The change-description script ran against `origin/main` while the changed app was running.

Hosted Bugspray tools are unavailable in this session. No hosted rule selection, rule-set revision IDs, trace ID or Bugspray verdict could be obtained; those results remain **unverified**. The script reported its built-in Acorn detection fallback because hosted change-detection settings were unavailable. This warning does not count as a hosted review pass. Independent lint, render inspection and interaction/behavior checks above passed. No rule set or review configuration was edited.
