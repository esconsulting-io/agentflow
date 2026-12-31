---
description: Use this skill when the user asks for a short HTML video, animated explainer, timed visual story, frame-by-frame walkthrough, motion graphic, narrated-style sequence, or canvas artifact that should play, pause, and scrub inline in the chat timeline.
agents:
  - MainAgent
tags:
  - artifact
  - html
  - motion
  - design
required_artifacts:
  - motion_html_canvas
required_skills:
  - html-template-registry
---

# Motion HTML Canvas Playbook

For a manually advanced presentation or PowerPoint, use load_artifact_spec("deck") when available. It includes the slides skill.

Create a durable `motion_html_canvas` artifact when the user wants a timed visual sequence rather than a static artifact. You write the complete HTML frame deck yourself inside a `<motion_html_canvas>` tag in your response; the AgentFlow UI injects the playback runtime, and the server validates the document when the tag closes.

## When To Use

Use `motion_html_canvas` for:
- short animated explainers
- customer or account storyboards
- product walkthrough frames
- status briefings that benefit from pacing
- before/after comparisons
- lightweight "HTML video" artifacts

Do not use it when a static visual is enough. Start with `html_canvas` for raw HTML in chat and use motion only when time, reveal, or sequencing improves comprehension.

## Creation Flow

1. Decide the story arc: setup, evidence, contrast, recommendation, close.
2. Gather grounded facts. Do not invent metrics, names, dates, or facts.
3. Load `frame-contract.md` before writing the deck.
4. Load `html-template-registry` when the user asks for a beautiful, deck-like, presentation-like,
   editorial, branded, or open-ended visual treatment.
5. Load `animation-patterns.md` when the user explicitly wants animation polish or the piece is longer than a few frames.
6. Write the complete deck in one `<motion_html_canvas>` tag following the motion_html_canvas artifact spec, with frame durations adding up to the requested length (30 seconds when none is given) and the requested aspect ratio (16:9 by default).
7. Tell the user what the sequence covers and how long it is.

If the server returns validation feedback, fix exactly the reported violation and emit the corrected tag.

## Design Rules

- Treat this like short editorial motion graphics, not a webpage.
- If the user names a template or visual system, preserve its palette, typography, spacing rhythm, density, and decorative vocabulary unless doing so would violate the contract.
- Use big readable typography, strong layout, and SVG/data visuals when useful.
- Design for a fixed stage at the chosen aspect ratio that scales responsively.
- Avoid content cram: split ideas across frames and drop low-value detail.
- Avoid generic AI aesthetics, purple gradients on white, and repeated card grids.

## Story Rules

- Use 2-8 purposeful frames for most requests.
- One idea per frame. Split content instead of shrinking text.
- Make frame durations add up to the requested duration.
- Keep the last frame useful when paused or screenshotted.
- Prefer CSS transitions and keyframes scoped to the active frame.
- Include `prefers-reduced-motion` handling.

## Boundaries

V1 is a sandboxed HTML playback surface, not a video renderer. It does not export MP4/WebM yet, and it should not depend on external JavaScript libraries such as MapLibre. Treat maps and rich data viz as later trusted-runtime experiments unless the artifact contract changes.
