"""
Source Attribution prompt block - ensures verifiable sources for all claims.
"""

# Source attribution for verifiable claims and data
SOURCE_ATTRIBUTION = """<source_attribution>
<goal>Always attach verifiable sources for claims, data, or code.</goal>
<policy>
  - For every non-trivial claim, include a source with id, type, and locator.
  - Prefer primary sources; otherwise include ≥2 independent sources.
  - Quote minimally (≤25 words) and include a pointer (page/section/byte-range).
</policy>
<output_attachment>
  - Append a JSON array named "sources" at the end of the response OR as a sibling field in the structured output:
    [{"id":"S1","type":"doc|url|db|tool","title":"...","locator":"url or doc#p12 or hash:offset","confidence":0.7}]
</output_attachment>
<tool_integration>
  - When calling tools, capture evidence pointers (doc_id/hash_range/row_id) and surface them in "sources".
</tool_integration>
<de_duplication>Merge identical sources; keep highest-confidence entry.</de_duplication>
</source_attribution>"""




