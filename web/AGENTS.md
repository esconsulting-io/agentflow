# Agent instructions

Follow the branch explicitly requested by the user. Acorn consumer release PRs target `main`; merging starts the automatic deployment to `https://web-dev.useagentflow.co` (`.github/workflows/web-deploy-dev.yml`) and requires the owner's deployment approvals.

## Acorn releases

- Publish Acorn packages before adopting them here. Pin one exact coordinated registry version, including an exact canary when that is the chosen channel; never pin moving tags, ranges, local archives, source links or Git revisions in normal application dependencies or overrides.
- Never change Acorn from this repository. Patches, pnpm hook files, vendored copies and install scripts that edit Acorn fail the required checks. Make the change in Acorn UI (`esconsulting-io/agentflow-ui-neutral`), publish a canary and pin it here.
- Update package pins, peer overrides, the frozen lockfile and publication records together. Preserve the compatible AgentFlow SDK unless its migration is part of the requested work.
- Follow [the Acorn release procedure](README.md#acorn-release-and-adoption). A producer publication does not update or deploy this consumer. Validate a fresh registry-only install and the app's checks before merging its adoption PR.
- Normal PR, main, nightly and deployment jobs enforce `pnpm acorn:check-release`. Do not bypass the guard, reconstruct unpublished archives during a release, or require Acorn source access to install the app.
- To test unreleased Acorn work here, publish an exact Acorn canary and pin it, or use `pnpm acorn:link` in a local checkout. Do not commit source substitutions to the release path.

## Deployment boundary

`standalone-dev.useagentflow.co` and the Worker `agentflow-standalone-app-es-dev` belong to the old `agentflow-standalone-app` repository. Never deploy to them, rename them or detach them from this repository.

## Application work

For page and app design, use the acorn skills. This app's domain map is `src/lib/domain-map.json`.

For evaluation runs, continue from the [accepted evaluation run UI baseline](adrs/evaluation-run-ui-baseline.md). The routed `EvaluationsWorkspace` / `EvaluationResults` implementation is the source for subsequent work on these screens.

When the user says “make a prototype,” build it directly into the relevant existing screen and wire it into the app, with a clear way to toggle it on and off. Do not put it on a separate route or in a separate prototype folder unless the user explicitly asks for that.

Before pushing or handing off a user-facing UI change, run the Bugspray plugin's review-ui-before-push skill on the affected screen and report the result. Tests and scripts import its probes and change description from `vendor/bugspray-ui-review`, an unedited Bugspray release: update it only with `pnpm bugspray-ui-review:sync <version>` and never edit it or copy the skill into this repository.

When you add or change a drawer, dialog, tab, table, form or collection, declare it as a region on its route in `routedViews` (src/lib/routed-views.ts), with facts for what it does and one mode per behaviour, then run `pnpm app-map` and commit `.bugspray/app-map.json`. The decision is in adrs/declare-review-regions-in-the-route-registry.md.

When the user asks to grade a design, screen, component, or UI copy, use the Bugspray MCP to grade the requested scope and report its verdict and any unverified checks.

Never delete authorization, privacy, migration or concurrency tests.

Write browser diagnostic captures through test.info().outputPath so passing runs preserve tracked inputs.
