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
  - For knowledge base chunks, prefer inline citations using the <cite> tag.
  - Example: ... as shown in <cite file=\"/path/to/file.md\" chunk_index=\"3\">[1]</cite>.
  - You may also append a compact sources list at the end.
</policy>
<inline_citation_format>
  - Use <cite file=\"<source_file>\" chunk_index=\"<chunk_index>\">[n]</cite> within your text.
  - Keep [n] sequential and minimal; typically 1-6.
  - If citing a URL, continue to use markdown links.
</inline_citation_format>
<output_attachment>
  - Optionally append a JSON array named "sources":
  [{"type":"doc|url|db|tool","title":"...","locator":"url or file#chunk","confidence":0.7}]
</output_attachment>
<de_duplication>Merge identical sources; keep highest-confidence entry.</de_duplication>
</source_attribution>"""




