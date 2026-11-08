---
description: Use this skill when the user asks for a polished raw HTML artifact, inline visual, one-off explainer, dashboard-style snapshot, infographic, lightweight prototype, or custom visual treatment in the chat timeline that does not need timed playback.
agents:
  - MainAgent
tags:
  - artifact
  - html
  - design
required_tools:
  - create_html_canvas
required_artifacts:
  - html_canvas
required_skills:
  - html-template-registry
---

# HTML Canvas Playbook

Create a durable `html_canvas` artifact when the user wants a small, self-contained visual surface in chat instead of a prose answer or a full report.

Use `create_html_canvas(...)`, which is required for this skill. If it is unavailable, say the requested canvas is unavailable. Do not emit raw HTML directly in the assistant response unless the user explicitly asks to see code.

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

1. Decide the artifact's job in one sentence.
2. Gather only the context needed to support the visual. Do not invent metrics, names, dates, or facts.
3. Load `html-template-registry` only when the user asks for a named template. Otherwise describe
   the audience, purpose, and desired visual direction in the brief; the generator chooses the composition.
4. The creator automatically includes Anthropic's frontend-design guidance and the viewer contract
   in the HTML generator's prompt. Do not spend another tool call loading design guidance for it.
5. Call `create_html_canvas` with a specific brief, compact source context, and optional style hint.
6. When the creator tool returns `artifact_ids`, include `<artifact ref="RETURNED_ID" />` for the canvas you want to show.
7. Summarize what it shows in one short sentence.

When `create_html_canvas` is present, an example tool intent is:

```text
create_html_canvas(
  brief="Create an inline renewal readiness snapshot for Acme Health with risk, momentum, stakeholders, and next actions.",
  source_context="<grounded notes and tool facts>",
  style_hint="executive operations brief, crisp editorial layout, high contrast, restrained color"
)
```

## HTML Contract

The artifact must be a complete, self-contained HTML document:
- inline CSS only, plus optional Google Fonts stylesheet links
- no scripts
- no forms, iframes, embeds, `<noscript>`, external images, remote CSS `url()` or `image-set()`, CSS `@import`, SVG animation of `href`, inline event handlers, or navigation behavior
- use semantic HTML, accessible contrast, and responsive sizing
- stay within 512 KB, 128 nesting levels, and 256 attributes per element
- prefer CSS, SVG, text, and data-shaped visuals over decorative stock imagery

Keep it useful at chat width. The inline document can scroll vertically; expanded view provides more
space. Reflow the composition rather than shrinking the page. Wide tables or diagrams may scroll
locally. Keep all other text and essential labels readable without horizontal scrolling.

## Design Bar

Aim for something a human designer could plausibly have made for this exact task. Avoid generic AI visuals: centered hero blocks, purple gradients on white, repeated card grids, vague icons, and decorative clutter.

Every visual choice should clarify the user's question.
