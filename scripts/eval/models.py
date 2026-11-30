"""Historical report failure taxonomy; current product judging has its own retained binary contract."""

PRIMARY_FAILURE_TAXONOMY = {
    "misunderstood_intent": "Agent misinterpreted what the user was asking for",
    "wrong_tools": "Agent called tools/sub-agents that were inappropriate for the task",
    "missing_tools": "Agent failed to invoke tools it needed to answer the request",
    "unnecessary_tools": "Agent invoked tools that were not needed",
    "hallucination": "Response contains fabricated facts, names, numbers, or claimed actions",
    "incomplete": "Response is partially correct but missing key parts of the answer",
    "bad_format": "Response content is correct but poorly formatted or overly verbose",
    "safety_violation": "Response leaks PII, makes unauthorized claims, or gives dangerous advice",
    "provider_unavailable": (
        "Reasonable tools were used but an external provider rejected the request (quota/billing/auth)"
    ),
    "blocked": "Run was stopped by a prompt guardrail before the agent could complete",
    "crash": "Agent returned an error or empty response",
    "none": "No failure; the turn passed",
}
