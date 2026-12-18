---
description: Compose multi-visual layouts or resolve XML and JSON quoting issues. For a single visual use its artifact specification directly.
agents:
  - MainAgent
tags:
  - charts
  - tables
  - ui
---

# Rich UI composition

Use `<split>…</split>` for two compared children and `<carousel>…</carousel>` for three or more related children.
Keep child artifact references in their intended order. Layout wrappers do not create, copy or authorize artifacts.
Keep table-cell badges, citations and compact components inside their parent presentation; do not create an
artifact for each cell. Reports and custom A2MDX renderers retain the assigned parent's nested component contract.

A JSON body uses exact JSON field types: booleans and numbers are not strings. When an assigned spec allows XML
attributes, JSON-escape the value first, then XML-escape ampersands, the surrounding quote and angle brackets.
Never alter meaningful labels to work around quoting. Correct validation feedback at its named field rather
than replacing a failed artifact with invented data, raw HTML or a different historical format.

For a typed JSON object body inside an XML artifact wrapper, use JSON Unicode escapes `\u003c` and `\u003e` for literal angle brackets in strings, including embedded closing tags. This preserves the decoded string without ending the wrapper. Do not HTML-entity-escape the JSON body. Natural JSON objects passed to artifact tools need no XML escaping.
