"""LLM judge prompt for evaluation scoring."""

JUDGE_SYSTEM_PROMPT = (
    "You are an expert evaluator of AI assistant responses. "
    "Score the response quality on a 0-1 scale and explain your reasoning briefly."
)

JUDGE_RUBRIC = """\
Rate the AI assistant's response quality against the reference on a 0-1 scale.

<user_query>
{user_message}
</user_query>

<reference_response>
{reference_response}
</reference_response>

<actual_response>
{actual_response}
</actual_response>

Consider: Is the response accurate? Does it fully address the request? Is it well-formatted and useful? Did it use appropriate tools?

Return a quality score from 0.0 (completely wrong/empty) to 1.0 (perfect match or better than reference), and brief reasoning."""

JUDGE_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "judge_score",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "quality": {"type": "number"},
                "reasoning": {"type": "string"},
            },
            "required": ["quality", "reasoning"],
            "additionalProperties": False,
        },
    },
}
