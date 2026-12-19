# Declare review regions in the route registry

## Context

Bugspray picks design rules for a change from the components it renders. Some rules depend on what an area of the screen does rather than which component builds it. The Question editor drawer saves each question on its own when `supportsQuestionSave` allows it, and otherwise hands edits to the question-set draft. Both modes render the same `AcornDrawer`, so component matching selects every drawer save rule for either mode and cannot say which one applies.

## Decision

Declare regions next to the routes they belong to, in `routedViews`. A region names its kind, the files that render it, an optional parent region, and only the facts that decide which rules apply, such as who saves its edits. A region whose behavior depends on state lists each mode with its own facts. Routine controls and layout stay out.

`pnpm app-map` generates `.bugspray/app-map.json` from the registry. Bugspray's `describe-ui-change.mjs` reads that file to report which regions and modes a change touches, and rules attach to a region's kind and facts. A test fails when the committed file falls behind the registry.

The pilot covers the Question sets tab (set editor, Questions collection, Question editor drawer), Topic Analytics and Agent Config. The Questions collection defines its columns inline, so there is no shared column set to declare yet.

## Consequences

Without the file, or for an unmapped file, Bugspray selects rules exactly as before. A region's view uses its tab's review path, so it matches the `--screen` describe-ui-review passes. Moving a region's behavior to another file means updating its `files`, or Bugspray reports a significant component in an unmapped file as a context gap.

[Route registry](../src/lib/routed-views.ts) · [App map generator](../scripts/ui-app-map.mjs) · [Question save modes](../src/lib/evaluations/state.ts)
