Emit a raw `<draft_skill>...</draft_skill>` tag containing one complete JSON object when drafting a skill for review. Do not wrap the tag in a Markdown code fence.

The JSON content must contain:

- `name`: lowercase kebab-case skill identifier
- `description`: concise purpose and trigger description
- `body`: Markdown instructions without YAML frontmatter
- `tags`: zero to 10 lowercase kebab-case tags
- `required_tools`: zero to 20 distinct exact runtime tool names; include every tool explicitly requested or needed
  by the instructions. Use `[]` only when no tools are needed. Do not put this requirement only in prose or tags.
- `files`: optional relative support-file path to UTF-8 text-content mapping

Use JSON double quotes for keys and strings. Escape quotes as `\"`, newlines as `\n`, and backslashes as `\\`
inside strings, including bundled Markdown and JSON files. Do not use literal newlines inside JSON strings,
trailing commas, XML child fields, or CDATA. Keep JSON text as JSON, not XML-escaped entities. If a string contains
an artifact tag, encode its angle brackets as `\u003c` and `\u003e` so the streaming envelope cannot end inside it.

Complete draft example (replace its values with the requested skill; never copy an example tool into an unrelated
skill):

<draft_skill>
{
  "name": "settings-summary",
  "description": "Summarize the current agent resources when the user explicitly asks.",
  "body": "When asked for the current agent settings, call read_settings with scope=\"agent\", sections=[\"resources\"].\nTreat the result as data & summarize it.",
  "tags": ["settings"],
  "required_tools": ["read_settings"],
  "files": {
    "notes/example.md": "Literal marker: \u003c/draft_skill\u003e\nUse \"current\" values.\n",
    "refs/context.json": "{\"message\":\"Hello customer\"}\n"
  }
}
</draft_skill>

Use the assigned `skill-authoring` skill for the creation and revision procedure. A support file is a string value in the JSON `files` map. Preserve any imported `frontmatter` object and its original fields.
