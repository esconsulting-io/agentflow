# Custom artifact authoring

Custom artifacts use the A2MDX document contract owned by
`framework/artifacts/custom_renderer.py`. New artifacts are created in the
catalog as available and unassigned; availability is managed separately from
authoring, and the Settings flow assigns the saved catalog row to agents.

## End-to-end flow

1. An administrator opens Settings -> Artifacts -> New artifact.
2. The SPA starts a conversation with `surface=artifacts_settings` and
   `custom_artifact_authoring={label, description}`.
3. The agent emits one `draft_artifact_renderer` body containing `mdx` and
   `example_data`.
4. The user reviews the rendered A2MDX preview, edits the source or example
   data in the draft sidebar, and saves it.
5. AgentFlow validates and persists the catalog definition with
   `available=true`.
6. The SPA attaches the new catalog row to the selected agents, beginning with
   `MainAgent` for the authoring flow.
7. A later chat emits runtime data only. The catalog's A2MDX source renders
   that data in the artifact panel.

## API surface

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/v1/artifact-types` | List catalog rows. |
| `GET` | `/api/v1/artifact-types/{id_or_name}` | Read one row and its teaching prompt. |
| `POST` | `/api/v1/artifact-types/from-draft/{draft_id}` | Save an authored draft. |
| `PUT` | `/api/v1/artifact-types/{id_or_name}` | Update catalog-managed metadata. |
| `PATCH` | `/api/v1/artifact-types/{id_or_name}/availability` | Change catalog availability. |
| `POST` | `/api/v1/artifact-types/{id_or_name}/archive` | Archive a user-created row. |
| `POST` | `/api/v1/artifact-types/{id_or_name}/restore` | Restore an archived row. |
| `GET` | `/api/v1/agents/{id}/artifacts` | List an agent's assigned rows. |
| `POST` | `/api/v1/agents/{id}/artifacts/{artifact_id}` | Assign a row to an agent. |
| `DELETE` | `/api/v1/agents/{id}/artifacts/{artifact_id}` | Remove an assignment. |
| `GET` | `/api/v1/artifacts/types` | Runtime render configuration used by chat. |

The create request does not accept `available`. New rows are available by
contract; use the availability endpoint for catalog administration. The
authoring metadata also does not contain availability.

## A2MDX definition

The draft body has exactly these fields:

```json
{
  "mdx": {
    "catalog_id": "basic",
    "source": "@surface account-snapshot catalog=basic\n\n@root\n<Column id=\"root\"><Text id=\"name\">{{/name}}</Text></Column>"
  },
  "example_data": {"name": "Acme"}
}
```

The source has one `@surface` directive, an optional `@data` JSON object, and
one `@root` component tree:

```text
@surface account-snapshot catalog=basic

@data
{"name":"Acme"}

@root
<Column id="root">
  <Text id="name">{{/name}}</Text>
</Column>
```

Only the `basic` catalog is supported. Every component has a unique stable `id` and quoted string attributes.
The maintained [authoring skill](../skills/artifact-authoring/SKILL.md#catalog-constraints) lists the supported
components, and its [A2MDX grammar](../skills/artifact-authoring/references/a2mdx-grammar.md) defines their attributes
and data contracts. Use these contracts for layout, charts, filters, indicators, supplied calendars/boards/maps/diagrams,
forms, and authenticated media/document/file references.

`Table searchable="true"` adds the shared table search input. It filters all rows by the formatted visible cells
before pagination, ignoring case, and returns to the first page when the query changes. Clearing the query restores
the original dataset. Search state is local to the rendered instance and never changes the persisted artifact data.

Interpolation paths are slash-prefixed and resolve to flat exact keys without
the leading slash. For example, `{{/ticket_code}}` reads `"ticket_code"`. Inline
`@data` keys may be mirrored in `example_data`; the representative
`example_data` value is used for preview. Runtime data is passed directly to the
same source; missing referenced keys surface as an unavailable preview. Map pins
are data values; do not emit nested `Marker` tags.

`example_data` is representative preview data. Runtime artifact data must supply the same root keys; unknown or
missing keys are rejected. Component-bound datasets follow their explicit schemas from the grammar, including valid
empty datasets and optional fields. Other values retain their representative recursive keys and JSON types;
arrays may contain zero or more rows at runtime.

## Runtime ownership

The catalog owns the A2MDX source and the teaching prompt. A runtime artifact
body contains only data matching `example_data`; it must not repeat `mdx`,
`source`, `catalog_id`, or `example_data`. The SPA renders the catalog source
with the runtime body and keeps legacy `render_spec` rows readable for history.

## Legacy compatibility

Existing `render_spec` and `example_content` rows remain readable for history.
The draft save endpoint accepts only A2MDX definitions; no new authoring flow
creates or finalizes the legacy shape. New frontend code should check
`mdx_source` first and use the legacy renderer only when the catalog row has no
A2MDX definition.
