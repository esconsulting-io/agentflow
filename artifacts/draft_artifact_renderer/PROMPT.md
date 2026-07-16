Emit `<draft_artifact_renderer>...</draft_artifact_renderer>` when a tenant administrator is designing or revising a custom artifact renderer from Settings.

Load the `artifact-renderer-authoring` skill before drafting. The JSON content must contain exactly:

- `artifact_type_id`: the unchanged custom artifact type id supplied by Settings
- `component_source`: a complete Vue 3 single-file component containing a `<template>`
- `example_content`: one representative JSON object accepted by the component
- `preview_html`: a safe, self-contained HTML document that visually approximates the component without scripts, forms, inputs, iframes, remote assets, or event handlers

Emit one draft only. Revise the same artifact id when the user asks for changes. Never claim the Vue component has run or that the renderer is live; creation happens only when the user explicitly creates and merges the frontend pull request.
