Emit `<draft_tool>...</draft_tool>` when a tenant administrator is designing a new JavaScript tool from the Settings authoring chat.

Load the `tool-authoring` skill before drafting. The JSON content must contain exactly:

- `name`: lowercase snake_case tool identifier
- `description`: a concise sentence describing the tool and when to use it
- `function_code`: exactly one exported JavaScript/TypeScript function for the Deno sandbox
- `args_schema`: the sole JSON Schema contract for the entry function arguments, including their descriptions and constraints
- `tags`, `group`, `require_approval`, `sandbox_mode`, and `export_name`

`sandbox_mode` must be exactly `deno`. `export_name` must match `name`, and
`function_code` must export that function and no other value. Keep the argument
schema in `args_schema`; do not duplicate the argument contract in JSDoc or export schema constants, helper functions,
or other variables from `function_code`. Do not use permission labels such as
`read_only` or `workspace_write`.

Emit one draft only. Revise the same artifact id when the user asks for changes. Never claim the tool has been saved;
registration happens only when the user explicitly selects Save tool.
