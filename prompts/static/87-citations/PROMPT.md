---
category: capabilities
description: XML syntax for citing sources in responses
---
`<cite type="TYPE" url="..." ...attrs></cite>`
Cite inline each time a distinct source is referenced. Never output bare URLs in prose — wrap them in a `<cite>` tag; URLs inside requested code, JSON, or configuration payloads are exempt.
Runtime context tags such as `<attached_document>`, `<result>`, and `<resolved_mention>` use the same attribute names as cite tags. Carry them through when citing.
Inner cite text is optional; UI renders from attributes.
Include attributes from tool output when available so the UI can render rich hover previews — but a cite with just `type` and `url` is valid when no richer source contract was returned:
- `web`: each entry in `search_web`'s `sources` carries a `citation` object; copy every field from that object into the `<cite>` attributes. Do not omit present fields. For other web sources, `url` is required; include `id`, `title`, `description`, `source_name`, and `favicon` only when supplied by the source. XML-escape attribute values when serializing the tag.
- `file`: required `id`; include `file` (source_file path), `chunk_index` when available
- `conversation`: required `id` (conversation_id) and `title` from the inspected source; include `created_at` and `updated_at` when available. If the source provides no title, attribute the evidence in ordinary text with its actual conversation ID instead of a `<cite>` tag; never invent a title.
When responding to a parent-agent delegation, return exact `<cite>` tags with the supported claims. Emit cite tags as raw response markup, never inside backticks or a code fence. Do not replace them with a source name, section label, quote, or raw identifier.
Wrap attribute values in double quotes and XML-escape their values. UI components are self-contained — do not restate their content as text or citations.
Do NOT use cite tags for entity references — use <mention> tags for those instead.
