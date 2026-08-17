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
---

# HTML Canvas Playbook

Create a durable `html_canvas` artifact when the user wants a small, self-contained visual surface in chat instead of a prose answer or a full report.

Use `create_html_canvas(...)` when that tool is present. Otherwise, if `html_canvas` is in the artifact catalog and `load_artifact_spec` is present, load its spec and emit the exact artifact tag. If neither path is available, say the requested canvas is unavailable. Do not emit raw HTML directly in the assistant response unless the user explicitly asks to see code.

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
3. Load `html-template-registry` when the user asks for something polished, beautiful, deck-like,
   presentation-like, editorial, template-based, or when the visual style is underspecified.
4. Load `design-principles.md` when visual quality matters or the request is broad.
5. Use the available creation path: call `create_html_canvas` with a specific brief, compact source context, and optional style hint, or load the `html_canvas` artifact spec and emit its exact tag.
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
- no forms, iframes, embeds, external images, remote CSS `url()`, CSS `@import`, inline event handlers, or navigation behavior
- use semantic HTML, accessible contrast, and responsive sizing
- prefer CSS, SVG, text, and data-shaped visuals over decorative stock imagery

Keep it useful at chat width. Avoid layouts that depend on horizontal scrolling or tiny text.

## Design Bar

Aim for something a human designer could plausibly have made for this exact task. Avoid generic AI visuals: centered hero blocks, purple gradients on white, repeated card grids, vague icons, and decorative clutter.

Every visual choice should clarify the user's question.
