---
description: Design a static HTML canvas for a custom layout, visual explainer, infographic or prototype. Use matching native artifacts for standalone visuals.
agents:
  - MainAgent
tags:
  - artifact
  - html
  - design
required_artifacts:
  - html_canvas
required_skills:
  - html-template-registry
---

# HTML Canvas Playbook

Use `html_canvas` when the user asks for a rendered HTML document or the design needs a custom layout.
For ordinary visuals, use their native formats directly. For a document to read or export, prefer a report.
Use motion_html_canvas for timed playback when available. Return HTML source as code only if requested.

## Creation Flow

1. Decide the artifact's job in one sentence: its subject, audience, and the question it answers.
2. Gather only the context needed to support the visual. Do not invent metrics, names, dates, or facts.
3. Read `references/frontend-design.md` from this skill before designing your first canvas in a conversation. Apply it within the host rules below, which take precedence.
4. Load `html-template-registry` only when the user asks for a named template or a template-led treatment.
5. Plan the design (palette, type, layout) against the request, then write the complete document in one `<html_canvas>` tag following the html_canvas artifact spec.
6. Summarize what the canvas shows in one short sentence.

If the server returns validation feedback, fix exactly the reported violation and emit the corrected tag.

## Host Rules

These override general design guidance:
- The user's request and style direction own the visual direction. There is no mandatory layout, component kit, or palette.
- Plan and critique while you write; you cannot take screenshots of the result or ask the reader mid-document.
- Preserve supplied facts exactly; do not invent causes, trends, or health thresholds.
- Prefer CSS, SVG, gradients, layout, typography, and data-shaped visual treatments.
- This is a responsive document, not a fixed-size slide. The inline viewport is typically 320-800 CSS px wide and 320-560 CSS px tall; expanded view can be wider. Vertical scrolling is available. Do not lock the document to a viewport height or hide essential overflow.
- Reflow content to the available width. Base column count and typography on the space each item actually has, including long titles, currency values, and translated labels. Do not shrink the entire page to fit.
- Keep each numeric value together; never wrap between its digits to make a metric card fit. Give the value more space or move the card to another row. Do not print style instructions as visible metadata.
- Use native chart slots from the canvas spec for numeric charts. Reserve SVG for illustrations and diagrams. Size diagrams responsively and leave space for labels.
- Wide tables or diagrams may use a local scrollable region when necessary; keep surrounding text readable.
- Use accessible contrast and semantic HTML.
- Interaction comes only from native HTML and CSS as the spec describes. Do not imitate unavailable sliders or data-changing controls with decorative labels; describe any static alternative.
- Apply tenant branding only when it fits the request; the brand reference appended to the artifact spec is optional guidance, and the user's chosen style wins.

`references/frontend-design-license.md` records the provenance and Apache-2.0 license of the vendored design guidance.
