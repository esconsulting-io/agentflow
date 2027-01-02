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

For a manually advanced presentation or PowerPoint, use load_artifact_spec("deck") when available. It includes the slides skill.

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
- For compact utilities, start with the decision or input. The viewer already shows the title and actions. Omit repeated headings, decorative side stripes and explanatory copy that restates a label.
- Use a small named spacing scale. Leave 1rem between a heading and its controls and on both sides of a divider. Keep related labels and values close, align their outer edges, and use tabular figures for changing amounts.
- Keep short forms and calculators at a comfortable maximum width when expanded. Check the layout at 260px wide and at desktop width. Let controls wrap before they crowd one another.
- This is a responsive document, not a fixed-size slide. Allow for inline chat or a narrow side panel and for expansion. Respond to container resizing and leave view controls to the host. Vertical scrolling is available. Do not lock the document to a viewport height or hide essential overflow.
- Reflow content to the available width. Base column count and typography on the space each item actually has, including long titles, currency values, and translated labels. Do not shrink the entire page to fit.
- Keep each numeric value together; never wrap between its digits to make a metric card fit. Give the value more space or move the card to another row. Do not print style instructions as visible metadata.
- Embed an existing chart, table, metric, KPI card or generated image with an empty `<figure data-artifact="art_ID"></figure>` using its exact ID from this conversation. Limit embedded artifacts and native charts to eight combined.
- Use native chart slots from the canvas spec for numeric charts. Reserve SVG for illustrations and diagrams. Size diagrams responsively and leave space for labels.
- Wide tables or diagrams may use a local scrollable region when necessary; keep surrounding text readable.
- Use accessible contrast and semantic HTML. For unbranded utilities, support the browser’s dark preference with `prefers-color-scheme`. Group exclusive options with a fieldset, legend and labeled radio buttons. Keep keyboard focus visible and distinguish the selection without relying on hue alone.
- Interaction comes only from native HTML and CSS as the spec describes. Do not imitate unavailable sliders or data-changing controls with decorative labels; describe any static alternative.
- Apply tenant branding only when it fits the request; the brand reference appended to the artifact spec is optional guidance, and the user's chosen style wins.

`references/frontend-design-license.md` records the provenance and Apache-2.0 license of the vendored design guidance.
