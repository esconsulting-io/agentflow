---
description: Use this skill when choosing a polished visual template for an html_canvas artifact, or a motion_html_canvas artifact when that type is available, especially for beautiful, deck-like, presentation-like, editorial, designed, animated, or open-ended HTML visuals in chat.
agents:
  - MainAgent
tags:
  - artifact
  - html
  - design
  - template
required_artifacts:
  - html_canvas
---

# HTML Template Registry

Use this skill to choose a reusable visual system before creating an
`html_canvas` artifact. The motion guidance below applies only when
`motion_html_canvas` is listed in `<available_artifacts>`; otherwise ignore it and
build a static `html_canvas`.

The registry is adapted from
https://github.com/zarazhangrui/beautiful-html-templates. It includes template
metadata plus the upstream `template.html` and small sibling source files as
support-file references. Use those source files to learn the visual system;
do not treat them as already-valid AgentFlow canvas HTML.

## When To Use

Load this skill when:
- the user asks for something polished, beautiful, designed, editorial, deck-like, presentation-like, or template-based
- the user asks for an HTML video, motion brief, animated explainer, short frame deck, or visual story,
  and `motion_html_canvas` is listed in `<available_artifacts>`
- the brief has a clear content goal but weak visual direction
- the artifact needs stronger taste than the default canvas prompt can infer

Skip it when:
- the user gave an exact brand or visual system to follow
- a plain prose answer, report, table, or existing artifact type is a better fit
- the artifact is a tiny utility widget where template selection would add overhead
- the user explicitly wants raw code rather than a rendered artifact

## Selection Flow

1. If the user's taste is unclear and you can ask without slowing the task down, ask one concise tone question.
2. Load `templates/index.md` and shortlist by mood, tone, density, scheme, and formality.
3. Prefer one template for normal artifact generation. Offer three options only when the user explicitly wants to choose.
4. Load `templates/<slug>.md` for the selected template.
5. Load `source-templates/<slug>/template.html` before calling the canvas tool.
   If the template file lists `styles.css`, load it too. Read `deck-stage.js`
   only when you need to understand navigation or slide structure; never copy it
   into an artifact.
6. Convert the selected source template into a compact `style_hint`.
7. Use the creator tool for the chosen canvas type when it is present (`create_html_canvas`, or `create_motion_html_canvas` for an available motion canvas), then present the returned ID with `<artifact ref="RETURNED_ID" />`. Otherwise load that type's artifact spec and emit its exact tag. Never choose a canvas type that is missing from `<available_artifacts>`.

The `style_hint` should include:
- selected template name and slug
- palette and typography constraints
- layout/decorative vocabulary to preserve
- density/formality expectation
- any avoid-for warning that matters to the user's audience

## Canvas Adaptation Rules

- Treat each template as a visual system, not as copy-paste HTML.
- Use the source HTML to identify layout classes, slide structures, chrome,
  decorative motifs, SVG vocabulary, spacing, typography, and data/component patterns.
- Keep the palette, font families, hierarchy, spacing rhythm, and decorative vocabulary.
- Adapt slide/deck language into a single chat-sized surface for `html_canvas`.
- When `motion_html_canvas` is available and chosen, adapt slide/deck language into timed frames instead.
- Remove or rewrite upstream `<deck-stage>`, navigation scripts, script tags,
  externally loaded CSS files, external images, iframes, forms, and unsupported HTML.
- Keep only the external links the sandbox contract in the `html_canvas` artifact spec allows; drop every other remote asset.
- If a template's upstream runtime is mentioned, ignore it and rely on the AgentFlow canvas runtime.

## Practical Defaults

- Professional B2B, consulting, investor update: start with `blue-professional`, `signal`, or `monochrome`.
- Confident design-led data/storytelling: start with `neo-grid-bold`, `block-frame`, `raw-grid`, or `creative-mode`.
- Quiet research, policy, academic, literary: start with `monochrome`, `cartesian`, `vellum`, or `cobalt-grid`.
- Warm editorial or community: start with `soft-editorial`, `long-table`, `grove`, `mat`, or `pin-and-paper`.
- Playful, informal, retro, high-energy: start with `capsule`, `daisy-days`, `scatterbrain`, `retro-windows`, `8-bit-orbit`, or `studio`.

## Files

- `templates/index.md`: compact registry of all templates.
- `templates/<slug>.md`: one file per template with fit, palette, typography, and a style hint seed.
- `source-templates/<slug>/template.html`: upstream HTML source to study before emulating a template.
- `source-templates/<slug>/styles.css`: optional upstream CSS source for templates that split styles.
- `source-templates/<slug>/deck-stage.js`: optional upstream deck runtime source. Use for understanding only.
- `source-license.md`: upstream MIT license notice.

Implementation note: large upstream source files are stored in git as gzip
support files to keep pull requests reviewable. The skill loader exposes them
at their original paths, so use the `.html`, `.css`, and `.js` paths above with
`load_skill`; do not request `.gz` paths.
