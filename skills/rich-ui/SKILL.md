---
description: Group visuals for comparison or browsing, or resolve XML and JSON quoting issues. Each visual uses its own artifact specification.
agents:
  - MainAgent
tags:
  - charts
  - tables
  - ui
---

# Rich UI composition

For side-by-side comparison, wrap two items in `<split>…</split>`. For browsing three or more related items, use `<carousel>…</carousel>`.
Write the layout directly in the reply. Put each new item’s XML or existing artifact reference inside the wrapper in reading order. No file or layout artifact is needed.
Keep table-cell badges, citations and compact components inside their parent presentation; do not create an
artifact for each cell. Reports and custom A2MDX renderers retain the assigned parent's nested component contract.

A JSON body uses exact JSON field types: booleans and numbers are not strings. When an assigned spec allows XML
attributes, serialize arrays and objects as JSON first. Then XML-escape ampersands, the surrounding quote and angle brackets.
Never alter meaningful labels to work around quoting. Correct validation feedback at its named field rather
than replacing a failed artifact with invented data, raw HTML or a different historical format.

For a typed JSON object body inside an XML artifact wrapper, use JSON Unicode escapes `\u003c` and `\u003e` for literal angle brackets in strings, including embedded closing tags. This preserves the decoded string without ending the wrapper. Do not HTML-entity-escape the JSON body. Natural JSON objects passed to artifact tools need no XML escaping.
