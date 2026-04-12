"""
Structured Output Enforcement prompt block - ensures strict schema compliance.
"""

from framework.prompts.block_registry import static_block

# Structured output enforcement for JSON schema compliance
STRUCTURED_OUTPUT_ENFORCEMENT = static_block(
    "structured_output_enforcement",
    """<structured_output_enforcement>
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
</structured_output_enforcement>""",
    category="capabilities",
    description="Schema validation for strict JSON output",
)


def get_structured_output_enforcement(schema_json: str) -> str:
    """
    Generate structured output enforcement block with specific schema.

    Args:
        schema_json: The JSON schema to enforce

    Returns:
        Formatted structured output enforcement block
    """
    return STRUCTURED_OUTPUT_ENFORCEMENT.replace("{SCHEMA_JSON_HERE}", schema_json)
