# Tools drawer prototype

Run from the repository root.

```sh
pnpm exec vite --config prototypes/tools-detail-drawer/vite.config.ts
```

Open [Search accounts](http://127.0.0.1:48826/?tool=search-accounts). The parameter breakdown follows the snc-spa row layout. Types align to the right, an asterisk marks required inputs, and descriptions appear under top-level inputs. Indented branch markers identify fields within an object or array item. The table and code buttons switch between the breakdown and the read-only JSON schema. Tool metadata sits in the side rail and moves below the parameters when the drawer narrows.

Close the drawer to switch records. **Get workspace time** has no input parameters. **Look up a ticket** shows how the drawer handles an unavailable schema.

The preview uses sample records for `/configuration/tools?section=tools`. It uses the updated Skills drawer’s shell and stacked information list, and the SNC-SPA Tools view’s parameter breakdown.

## Edit a tool

Choose **Edit** in the drawer header. Availability and approval are workspace settings. Fixed arguments appear when the tool exposes a lockable argument. For each one, choose **Agent decides** or **Fixed**. For nullable arguments, fixing to **Workspace default** always uses the workspace value.

- [Build account brief](http://127.0.0.1:48826/?tool=build-account-brief) shows custom-tool description, group, tags, and icon. It builds its brief from a fixed template. The catalog has no display-name override.
- [Draft renewal reminder](http://127.0.0.1:48826/?tool=draft-renewal-reminder) shows the standalone app’s uploaded-export rename path. The API name changes the name agents and callers use.
- [Look up a ticket](http://127.0.0.1:48826/?tool=lookup-ticket) shows an MCP tool’s server-owned identity. An MCP server’s own name and icon are configured in **MCP Servers**. The tool still has workspace availability and approval settings.
- [Get workspace time](http://127.0.0.1:48826/?tool=get-workspace-time) shows a built-in definition with workspace settings.

SNC-SPA’s Tools catalog edits availability, the workspace approval default, and supported fixed arguments. The custom icon represents the SDK’s custom-tool update capability. Metadata editing and uploaded-export rename come from the standalone app’s existing tool settings. This preview represents those saves in memory. Reloading restores the sample data.

## Test a tool

Choose **Test tool** in the drawer header. The tool overview stays beside the test panel when there is room. On a phone the test panel fills the drawer body. Close the test panel to return to the selected tool.

- **Search accounts** accepts `Northstar` as a query. Try a filter such as `{"status":"active"}`, or sort with `[{"field":"name","descending":true}]`. Use **Fields** to fill out the form or **JSON** to edit the arguments directly, such as `{"query":"Northstar","limit":1}`. Valid values carry across both tabs. The panel checks inputs and returns matching sample records.
- **Get workspace time** runs without parameters and returns a text result.
- **Draft renewal reminder** asks for an account ID and a channel. Use `acc_northstar_health` and **email** to try approving or denying a sample run.

Tests prefer MainAgent when assigned and otherwise use the first assigned agent in catalog order. The sample runner uses the saved workspace approval setting and applies fixed values when the tool declares them. **Build account brief** accepts `acc_northstar_health` and returns a brief built from sample account data. Tests run locally.
