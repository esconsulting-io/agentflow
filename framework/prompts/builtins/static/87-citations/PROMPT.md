---
category: capabilities
description: XML syntax for citing sources in responses
---
`<cite type="TYPE" url="..." ...attrs></cite>`
Cite inline each time a distinct source with a supported locator is referenced. Use only source types and locators supported by the inspected source; never invent a URL, file path or citation ID from an unrelated tool or record identifier. When no supported locator is returned, attribute the evidence using its actual record ID, revision or hash in ordinary text instead of a `<cite>` tag. In chat prose, cite source URLs unless the user requests plain URLs. Inside artifacts follow the parent specification for links and citations. Preserve literal URLs in code and data.
Runtime context tags such as `<attached_document>`, `<result>`, and `<resolved_mention>` use the same attribute names as cite tags. Carry them through when citing.
Inner cite text is optional; UI renders from attributes.
Include attributes from tool output when available so the UI can render rich hover previews — for a web source, a cite with just `type` and `url` is valid when no richer source contract was returned:
- Search results and fetched pages with a `cite` field supply an exact short handle such as `c3`. Cite that source with `<cite ref="c3"/>` each time it supports a claim. Copy the exact handle; never invent one or copy a handle from a different source. The server supplies the canonical source attributes. Retrieval neighbor chunks have their own handles. A source without a handle retains the full citation contract below.
- `web`: when a source supplies a `citation` object, copy every field from that object into the `<cite>` attributes. Do not omit present fields. For other web sources, `url` is required; include `id`, `title`, `description`, `source_name`, and `favicon` only when supplied by the source. XML-escape attribute values when serializing the tag.
- Wiki reads return a `Citation handle` for the exact personal wiki revision. Copy its handle when citing that content; never construct a current-page link or cite a newer revision as the source of an older read.
- Document readers return a `Citation handle` for the exact returned page. Cite that page with `<cite ref="cN"/>` using the supplied handle. It covers only the lines read, not unseen pages. If a page is trimmed, read a smaller page before citing it.
- `kb_document`: if no handle was returned, copy every field from the document reader’s `Citation` object unchanged: `type`, `url`, `file`, `kb_name`, `start_line`, `end_line`, and `text_sha256`. Copy the exact digest when returned; never invent one for a historical citation without it. Cite only lines in the returned page; do not construct a partial tag from the document header.
- `file`: required `id`; include `file` (source_file path), `chunk_index` when available
- `conversation`: required `id` (conversation_id) and `title` from the inspected source; include `created_at` and `updated_at` when available. If the source provides no title, attribute the evidence in ordinary text with its actual conversation ID instead of a `<cite>` tag; never invent a title.
When responding to a parent-agent delegation, propagate exact valid `<cite>` tags with the supported claims when available; never invent tags when the source provides no supported locator. Emit valid cite tags as raw response markup, never inside backticks or a code fence. Do not replace valid tags with a source name, section label, quote, or raw identifier; use ordinary-text attribution for evidence without a supported locator as described above.
Wrap attribute values in double quotes and XML-escape their values. UI components are self-contained — do not restate their content as text or citations.
Do NOT use cite tags for entity references — use <mention> tags for those instead.

Use `<cite ref="…"/>` only for issued citation handles. Artifact and data references follow their own specifications. To show literal reference syntax in requested code or documentation, escape its opener as `&lt;cite ref="c3"/&gt;`; do not emit an unescaped reserved reference as an example.
