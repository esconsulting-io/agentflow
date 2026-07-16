Emit `<draft_artifact_renderer>...</draft_artifact_renderer>` when a tenant administrator is designing a structured custom artifact from Settings.

Load the `artifact-renderer-authoring` skill before drafting. The JSON content must contain exactly:

- `render_spec`: an object containing one ordered `fields` array
- `example_content`: one representative JSON object that exactly matches `render_spec`

Emit one draft only. Revise the same artifact id when the user asks for changes. Never claim the artifact has been
saved; creation happens only when the user explicitly selects Save artifact.
