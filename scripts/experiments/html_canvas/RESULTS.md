# Local development evidence — 2026-10-24

## Delivered

- `create_html_canvas` automatically includes the unmodified, pinned Anthropic frontend-design skill.
  The host wrapper keeps the single-call JSON response, source facts and sandbox authoritative.
- The generator is told the viewing sizes, document scrolling behavior, numeric-value and chart-label
  constraints. No layout template or new production render/repair loop.
- The SPA inline viewer is a bounded document viewport rather than a fixed 16:9 click overlay.
  Text selection and iframe input are no longer blocked. The centered hover/focus Open preview control
  opens the expanded view. The duplicate header open icon is removed; HTML download remains.
- The standalone benchmark has 20 synthetic cases, paired prompts, model selection, repeated runs,
  randomized request order, saved prompts/results and token/latency summaries.
- The SPA development-only review page reuses `SandboxedHtmlFrame`, hides variant identity by default,
  and lets a reviewer select 320, 560, 800 or 1280 px widths. It is not added to application routes.

## Real runs

All calls used the isolated local tenant and the normal provider accounting path. No production data,
deployment, package publication or default model change. One attempt per case; these are exploratory
measurements, not statistically reliable model rankings. Elapsed times include provider-adapter work.

| Run | Model | Generated | Median | p95 | Total provider tokens | Safety repairs |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Initial baseline, 20 briefs | gpt-5.4-mini | 20/20 | 14.197s | 17.865s | 65,408 | 0 |
| Initial revised prompt, 20 briefs | gpt-5.4-mini | 20/20 | 16.569s | 24.540s | 113,545 | 0 |
| Final baseline, 4 briefs | gpt-5.4-mini | 4/4 | 12.879s | 13.241s | 9,569 | 0 |
| Final refined prompt, same 4 briefs | gpt-5.4-mini | 4/4 | 19.069s | 21.248s | 24,365 | 0 |
| Final refined prompt, same 4 briefs | gpt-5.4 | 4/4 | 21.801s | 29.746s | 21,863 | 0 |

The 20-case run preceded the final numeric wrapping/SVG label refinements. The final four briefs
were scorecard, large-values, svg-labels and intentional-overlap. Each capture saves its exact prompt
and hash. Do not report the initial 20-case results as a full evaluation of the final prompt.

Local captures: `/private/tmp/canvas-benchmark-20`, `/private/tmp/canvas-benchmark-final-smoke`,
and `/private/tmp/canvas-benchmark-stronger-smoke`. They contain synthetic HTML and metrics only;
rerun commands are in README.md. An initial failed setup smoke is excluded from these runs: it
exposed missing accounting initialization before the benchmark was corrected. It is retained locally
as `/private/tmp/canvas-benchmark-smoke-02`; its failed attempts must not be presented as generation results.

## What visual verification actually established

- The initial 40 outputs were rendered through the shared sandbox at all four widths: 160 advisory
  document-width measurements, saved as `geometry.json`. Four measurements showed root overflow
  across two baseline samples. These are signals, not a visual success rate: internal SVG collisions
  can occur without any root overflow, and the intentional-overlap brief permits decorative overlap.
- Actual-agent conversation `conv_e32d704c087e` created a new canvas using a brief/source context,
  without supplying finished HTML. The first output still had broken numeric wrapping and SVG labels.
  The user reported the same chart-label problem. It is a recorded failure, not a passing acceptance case.
- After the generic prompt refinement, a fresh actual-agent canvas titled **Revenue comparison check**
  gave the long value its own row and used HTML/CSS labels for a comparison with a single scale.
  Expanded rendering and the real HTML download were verified. Browser-driven navigation to the footer
  reached the lower document (scrollTop 333), exposing the entire corrected comparison without clipping.
  The downloaded file retained all five
  supplied numeric values, the CSP, and no scripts.
- The inspected inline viewport was 642 px wide and about 497 px tall; iframe pointer events are enabled.
  Scrollable document geometry is present. Native wheel/keyboard scrolling inside the sandbox could
  not be conclusively verified with this browser automation session, so do not claim that interaction
  passed solely from source or geometry. The iframe input path needs a manual scroll acceptance check.
- Another fresh final-prompt mini output still crowded an SVG category label against the plot. The
  stronger-model SVG sample separated category labels better, but four samples are insufficient to
  select a new default. Generated explanatory copy also remains overly self-referential in some outputs.

**Conclusion:** the input and viewer changes are implemented, but prompting alone has not established
reliable visual quality. Do not label all canvases fixed. Full blinded visual scoring and repeated
paired samples remain before deciding on a model upgrade or selective screenshot review. No automatic
visual reviewer, quality rejection gate or layout-specific renderer has been added to production.

## Verification

- Backend: 56 focused canvas generation, HTML safety, streaming and shared-update tests passed.
- Frontend: 17 viewer/sandbox tests passed; ESLint, Prettier, test-policy and UI-system checks passed.
- Python: focused Ruff and Pyright passed. Final wheel built and includes the exact skill and license.
- Negative mutation: removing the inline keyboard-entry attribute fails the intended saved-document
  regression test; restored implementation passes. Fullscreen focus-loop coverage also includes the frame.
- Existing safety, error, cancellation and edit-preservation tests were retained. No tests assert skill
  wording or mirror the responsive CSS. Layout claims require rendered evidence.
- The official frontend `typecheck:check` passed against the existing baseline (1,080 known errors);
  the first raw compiler attempt exhausted its default heap. No baseline was raised to hide errors.

Viewer information clarity only: 94/100 (A): action clarity 19/20, scanability 23/25, copy economy 19/20,
consistency 14/15, progressive disclosure 19/20. This grades the quiet viewer controls, not generated
document design quality. No new general UI guidance rule is needed; existing shared sandbox and artifact
archetype guidance still owns the surface. No migration, SDK contract or new runtime dependency is required.

## Optional brand guidance acceptance

The shared brand visual reference now states a relevance-first policy: tenant settings do not make every
artifact a branded deliverable. The user's style, reference image, template or another brand takes
precedence without an opt-out. Identity, logos, slogans and company facts are optional authoring choices
when the ask calls for them, never framework-inserted content. Existing designs should be preserved on edits.

`get_artifact_brand_guidance` reuses the existing renderer and effective profile/assets accessors.
HTML and motion generators receive the reference before generation; `load_artifact_spec` includes it
for built-in and custom authored artifacts. Finished supplied HTML is untouched. Missing visual settings
or an installation without the managed brand skill produce no reference. Actual storage errors propagate.
Company overviews are not duplicated into every visual-authoring request; the existing company-context
and brand skill paths retain that role.

No new model/web calls, caches, asset injection, export styling, renderer overrides, migration or API fields.
Each guidance lookup performs two fixed SQL reads through existing accessors, independent of palette or
catalog size, with no writes. It happens once outside catalog iteration and once per helper generation,
not per visual element or repair attempt. There is no cross-session cache to mix runtime scopes.

Live checks in `conv_e32d704c087e`, using a temporary synthetic brand (Forest #147D64, Source Sans 3):

- `art_24b38f7c477c`, Quarterly revenue update: relevant company asset used the saved accent and font.
- `art_fb83ad808e2c`, Electric Night: the requested #FFF7ED background, #7C3AED accent and Georgia font
  won; the saved green was absent. Neither HTML document included the configured company name or an image.
- `art_58eb657e1faf`, Field observations: `load_artifact_spec` returned the brand reference, while the
  report stayed two factual sentences and a table about synthetic cloud-cover readings, without company identity.
- Previous local brand settings were restored after the checks. Created HTML keeps its authored styling.

Verification: 87 focused component/unit tests passed; Ruff, focused Pyright and diff checks passed.
Removing either brand-delivery hook makes the corresponding integration test fail; restored code passes.
Tests cover absent settings, absent managed skill, read failures, refreshed effective data, supplied HTML,
both canvas formats, and built-in/custom spec paths without asserting policy wording. A pre-existing
standalone import cycle was fixed by moving prompt-cache invalidation to its write boundary; its tests
now load the company prompt through the production discovery mechanism.

The final wheel includes the actual `.j2` brand templates, byte-checked against source. The package-data
and source-distribution patterns previously omitted them. No packages were published. The source was verified locally before publication in focused PRs; no merge or deployment was performed.
