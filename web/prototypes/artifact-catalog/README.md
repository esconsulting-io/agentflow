# Artifacts drawer prototype

From the AgentFlow Standalone App repository, run:

```sh
pnpm exec vite --config prototypes/artifact-catalog/vite.config.ts
```

[Open the Chart drawer](http://127.0.0.1:48834/?v=1&artifact=chart). Select **Agent instructions** to read the instruction text. Close the drawer to pick another artifact from the catalog.

The prototype explores the drawer for `/configuration/artifacts`. The **Details** tab places the description and stacked information list together. Choose **Preview artifact** to open the rendered example beside the drawer. At narrow widths, the preview fills the available space and has a **Back to details** control.

## Edit an artifact

Open [Quarterly brief](http://127.0.0.1:48834/?v=1&artifact=quarterly_brief) and choose **Edit artifact** in the drawer header. Editing keeps the same drawer width and uses the Tools settings cards and floating save bar. **Reset to saved** restores saved values and keeps the form open. **Save changes** updates the catalog row, preview and details, then returns to the original view. **Done editing** asks whether to discard any unsaved changes.

| Example | Fields in the prototype |
| --- | --- |
| [Chart](http://127.0.0.1:48834/?v=1&artifact=chart) | Availability |
| [Quarterly brief](http://127.0.0.1:48834/?v=1&artifact=quarterly_brief) | Availability, name, description, display mode, streaming and agent instructions |
| [Renewal note](http://127.0.0.1:48834/?v=1&artifact=renewal_note) | Availability, name and description |
| [Renewal summary](http://127.0.0.1:48834/?v=1&artifact=renewal_summary) | Availability, name, description, MDX source and JSON example data |

## API mapping

The shared-alpha API uses `PATCH /api/v1/artifact-types/{artifact_type_id}`. One request can save `available` and changed definition fields. The catalog's display name maps to `label`. The technical ID in `name` is assigned at creation. Editing a custom definition requires management access at its creation scope.

- **System types** accept `available`.
- **Tag-based custom types** also accept `label`, `description`, `display_mode`, `supports_streaming` and the instruction `body`. The API also supports `icon`, `default_status`, `in_progress_status`, `actions`, `requires_review`, `review_resolves_on` and `summarizer_name`. The prototype focuses on the fields shown in the table.
- **Legacy custom renderers** accept `label` and `description` alongside availability.
- **Custom MDX renderers** accept `label`, `description`, `mdx_source` and `example_data` alongside availability. The server generates the agent instructions for both custom renderer types.

The prototype uses a sample tenant and applies the API-shaped changes in memory. Reloading restores the fixtures. The renderer preview uses the edited MDX and sample data. Generated instructions for the custom renderer examples use the fixture text.
