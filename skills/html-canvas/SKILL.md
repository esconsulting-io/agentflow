---
description: Use this skill when the user asks for a polished raw HTML artifact, inline visual, one-off explainer, dashboard-style snapshot, infographic, lightweight prototype, or custom visual treatment in the chat timeline that does not need timed playback.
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

Create a durable `html_canvas` artifact when the user wants a small, self-contained visual surface in chat instead of a prose answer or a full report. You write the complete HTML document yourself inside an `<html_canvas>` tag in your response; the server validates it against the sandbox contract when the tag closes and saves it. Show HTML source as code only when the user explicitly asks to see code.

## When To Use

Use `html_canvas` for:
- compact visual explainers
- account or workflow snapshots
- small data stories
- decision matrices
- rich status summaries
- lightweight UI mockups
- diagrams that benefit from typography, layout, color, or SVG

Do not use it for long documents, downloadable reports, editable drafts, or timed stories. Use `<report>` for reading/export workflows and `motion_html_canvas` for timed frame decks.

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
- Size SVGs responsively and reserve space inside their viewBox for complete axis and value labels. Avoid collisions between labels and marks. Use comparable units on a shared scale.
- Prefer normal HTML/CSS text flow for labels in simple comparisons. If using SVG text, budget the full label width before the plot and space for end values after it; align labels with text-anchor rather than guessing that they will fit. Show one scale per chart unless a second scale adds distinct information.
- Wide tables or diagrams may use a local scrollable region when necessary; keep surrounding text readable.
- Use accessible contrast and semantic HTML.
- Interaction comes only from native HTML and CSS as the spec describes. Do not imitate unavailable sliders or data-changing controls with decorative labels; describe any static alternative.
- Apply tenant branding only when it fits the request; the brand reference appended to the artifact spec is optional guidance, and the user's chosen style wins.

`references/frontend-design-license.md` records the provenance and Apache-2.0 license of the vendored design guidance.
