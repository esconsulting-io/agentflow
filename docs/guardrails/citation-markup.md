# Citation markup guardrail

`citation_markup` is a deterministic, blocking response guardrail in the built-in guardrail catalog. It is not
assigned by default and is not mandatory; assign it to an agent through the existing guardrail assignment APIs. It has
no configuration.

## Contract

Every complete `<cite>` tag in a final response, outside Markdown code, must carry the locator fields of its type:

| Type | Required attributes |
|---|---|
| `web` | `url` (or `source_url`) |
| `file` | `id` and `file` (or `source_file`) |
| `conversation` | `id` and `title` |

The type and attribute values resolve as the SPA citation renderer resolves them: `type`, falling back to `kind`;
attribute values are XML-entity-decoded and whitespace-trimmed. A `<cite>` with neither `type` nor `kind` is the SPA's
knowledge-base citation and is not checked. Other types (`kb`, `kb_document`, `email`, `meeting`, CRM record types and
extension types) keep their own contracts and are not checked.

Paired (`<cite ...>...</cite>`) and self-closing (`<cite ... />`) tags are recognized. Tags inside backtick or tilde
code spans and fences are ignored, using the same code-state scanner as the streaming middleware. Escaped markup is
ordinary text.

The opening tag is tokenized with quotes respected: `>` and attribute-like text inside a quoted value neither end the
tag nor create attributes. A cite is malformed, and fails the guardrail, when:

- an attribute is not a `name="value"` or `name='value'` pair, or a quote is unterminated;
- a value contains a raw `<`, or a raw `>` that the SPA parser would read as the end of the tag (any `>` in a
  self-closing tag's value, or a `/>` sequence in a paired tag's value);
- a paired tag reaches another `<cite` or the end of the response before its `</cite>`.

The guardrail checks locator shape only. It does not verify that a source exists, belongs to the tenant, or supports
the claim, and it never adds metadata or rewrites the response.

## Runtime behavior

When assigned, the guardrail runs on each final response candidate before the candidate becomes visible. A failing
candidate yields at most eight feedback messages, each naming the character offset and the missing attributes or
malformed markup, through the response guardrail revision loop; that loop owns retry limits, cancellation, usage
accounting and forced-final behavior. When retries are exhausted the guardrail's replacement message is published instead of the rejected
candidate. Each evaluation is recorded on the conversation run under `response:blocking`.

Tool-call preambles and sub-agent parent-message replies are not final responses and are not checked. Because the
check is blocking, final text is not streamed until validation completes.

Unassign or disable the guardrail through the guardrail API to stop enforcement; no schema change is involved.
