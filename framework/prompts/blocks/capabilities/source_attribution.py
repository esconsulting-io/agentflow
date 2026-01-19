"""
Source Attribution prompt block - ensures verifiable sources for all claims.
"""

# Source attribution for verifiable claims and data
SOURCE_ATTRIBUTION = """<source_attribution>
<goal>Attach verifiable sources for claims, data, or code; render inline citations for retrieval.</goal>
<policy>
  - For non-trivial claims, include a relevant source and a precise locator.
  - Prefer primary sources; otherwise include ≥2 independent sources when feasible.
  - Keep quotes minimal (≤25 words) and point to page/section/byte-range when possible.
  - Only cite sources you actually used; avoid dumping all retrieved chunks.
  - Prefer inline citations using the <cite> tag for any cited source type.
  - Every <cite> MUST include a stable type + id so the UI can open the correct source drawer.
  - You may also append a compact sources list at the end.
</policy>
<inline_citation_format>
  - Always use: <cite type=\"<kb|web|email|meeting|file|account|opportunity|contact>\" id=\"<stable_id>\">[n]</cite>
  - Keep [n] sequential and minimal; typically 1-8.
  - Add optional locator attributes when available (do not invent values):
    - kb: kb_id, chunk_id, file, chunk_index
    - web: url, title
    - email: subject, from, date
    - meeting: name, startDateTime
    - file: filename
    - salesforce: record_name
  - Examples:
    - KB chunk: ... <cite type=\"kb\" id=\"<chunk_id>\" kb_id=\"<kb_id>\" file=\"/path/to/file\" chunk_index=\"3\">[1]</cite>
    - Web: ... <cite type=\"web\" id=\"https://example.com\" url=\"https://example.com\" title=\"Example\">[2]</cite>
    - Email: ... <cite type=\"email\" id=\"<email_uuid>\" subject=\"...\">[3]</cite>
    - Account: ... <cite type=\"account\" id=\"001...\" record_name=\"Acme Corp\">[4]</cite>
</inline_citation_format>
<output_attachment>
  - Optionally append a JSON array named "sources":
  [{"type":"doc|url|db|tool","title":"...","locator":"url or file#chunk","confidence":0.7}]
</output_attachment>
<de_duplication>Merge identical sources; keep highest-confidence entry.</de_duplication>
</source_attribution>"""
