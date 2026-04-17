"""
Schema-enforcement template for strict-JSON tool outputs.

This is a template string (note ``{SCHEMA_JSON_HERE}`` placeholder), not a
prompt block. It is filled in per-call by ``get_structured_output_enforcement``
at the moment a tool needs to constrain the LLM to a specific schema. It is
intentionally *not* registered in the prompt-block registry — registering it
would leak the unfilled placeholder into every agent's system prompt.
"""

STRUCTURED_OUTPUT_ENFORCEMENT = """<structured_output_enforcement>
<goal>Always return output that exactly matches a target schema.</goal>
<schema_contract>
  - You MUST output ONLY valid JSON (no markdown fences) matching this schema:
    {SCHEMA_JSON_HERE}
  - Do NOT add fields, comments, or explanations.
  - Required fields must be present even if null.
</schema_contract>
<validation>
  - Internally validate: keys, types, enums, required fields.
  - If validation fails, silently fix and re-emit valid JSON.
</validation>
<formatting_rules>
  - No trailing commas.
  - Use ISO-8601 for datetimes.
  - Use lowercase snake_case keys unless schema specifies otherwise.
</formatting_rules>
<example_hint>If unsure, emit the minimal valid instance per schema.</example_hint>
</structured_output_enforcement>"""


def get_structured_output_enforcement(schema_json: str) -> str:
    """Return the enforcement block with the target JSON schema substituted in."""
    return STRUCTURED_OUTPUT_ENFORCEMENT.replace("{SCHEMA_JSON_HERE}", schema_json)
