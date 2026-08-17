---
description: Use this skill when the user asks for a short HTML video, animated explainer, timed visual story, frame-by-frame walkthrough, motion graphic, narrated-style sequence, or canvas artifact that should play, pause, and scrub inline in the chat timeline.
agents:
  - MainAgent
tags:
  - artifact
  - html
  - motion
  - design
required_tools:
  - create_motion_html_canvas
---

# Motion HTML Canvas Playbook

Create a durable `motion_html_canvas` artifact when the user wants a timed visual sequence rather than a static artifact.

Use `create_motion_html_canvas(...)` when that tool is present. Otherwise, if `motion_html_canvas` is in the artifact catalog and `load_artifact_spec` is present, load its spec and emit the exact artifact tag. If neither path is available, say the requested motion canvas is unavailable. The artifact is an HTML frame deck; the AgentFlow UI injects the playback runtime. Do not include your own script tags.

## When To Use

Use `motion_html_canvas` for:
- short animated explainers
- customer or account storyboards
- product walkthrough frames
- status briefings that benefit from pacing
- before/after comparisons
- lightweight "HTML video" artifacts up to 5-10 minutes

Do not use it when a static visual is enough. Start with `html_canvas` for raw HTML in chat and use motion only when time, reveal, or sequencing improves comprehension.

## Creation Flow

1. Decide the story arc: setup, evidence, contrast, recommendation, close.
2. Gather grounded facts. Keep the source context compact and relevant.
3. Load `frame-contract.md` before creating the artifact.
4. Load `html-template-registry` when the user asks for a beautiful, deck-like, presentation-like,
   editorial, branded, or open-ended visual treatment.
5. Load `animation-patterns.md` when the user explicitly wants animation polish or the piece is longer than a few frames.
6. Use the available creation path: call `create_motion_html_canvas` with the brief, target duration, aspect ratio, source context, and style hint, or load the `motion_html_canvas` artifact spec and emit its exact tag.
7. When the creator tool returns `artifact_ids`, include `<artifact ref="RETURNED_ID" />` for the sequence you want to show.
8. Tell the user what the sequence covers and how long it is.

When `create_motion_html_canvas` is present, an example tool intent is:

```text
create_motion_html_canvas(
  brief="Create a 45-second motion brief showing why Acme's support expansion is timely and what the team should do next.",
  duration_seconds=45,
  aspect_ratio="16:9",
  source_context="<grounded notes and tool facts>",
  style_hint="editorial command center, crisp data motion, warm accents, no generic hero layout"
)
```

## Story Rules

- Use 2-8 purposeful frames for most requests.
- One idea per frame. Split content instead of shrinking text.
- Make frame durations add up to the requested duration.
- Keep the last frame useful when paused or screenshotted.
- Prefer CSS transitions and keyframes scoped to the active frame.
- Include `prefers-reduced-motion` handling.

## Boundaries

V1 is a sandboxed HTML playback surface, not a video renderer. It does not export MP4/WebM yet, and it should not depend on external JavaScript libraries such as MapLibre. Treat maps and rich data viz as later trusted-runtime experiments unless the tool contract changes.
