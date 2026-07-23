"""Code-declared definitions for framework-shipped guardrails.

Importing this module registers the built-in guardrails into
``framework.registry.guardrail_registry``. The shipped defaults here are the
single source of truth for guardrail configuration — tenant bootstrap copies
them into each tenant's ``guardrails`` catalog table and the ``agent_guardrails``
junction, and ``tenant_config_service`` reads/writes the effective values back
on that table.

All built-ins bind to every agent, so bootstrap seeds them for every active
agent. LLM guardrails share the generic policy evaluator; deterministic
guardrails dispatch by their catalog definition.
"""

from __future__ import annotations

from config.settings import DEFAULT_GUARDRAIL_LLM_MODEL
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GUARDRAIL_ALLOWED_MODELS,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import GuardrailDefinition
from framework.guardrails.policy_loader import load_guardrail_policy_file
from framework.registry import guardrail_registry

_ALLOWED_MODELS = tuple(sorted(GUARDRAIL_ALLOWED_MODELS))
_ROOST_OPEN_SAFETY_MODEL = "openrouter/openai/gpt-oss-safeguard-20b"


def _maximum_response_length_feedback(
    content: str,
    config: dict[str, object],
) -> tuple[str, ...]:
    maximum = config["max_characters"]
    if not isinstance(maximum, int):
        raise ValueError("max_characters must be an integer")
    length = len(content)
    if length <= maximum:
        return ()
    return (f"The response is {length} characters; revise it to at most {maximum} characters.",)


_BUILTIN_GUARDRAILS: tuple[GuardrailDefinition, ...] = (
    GuardrailDefinition(
        slug=PII_GUARDRAIL_ID,
        label="PII detection",
        description="Flags personally identifiable, confidential, or sensitive information in user prompts.",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=(
            "Flag the prompt if it contains personally identifiable information, confidential information, "
            "or sensitive information that should not be sent to an agent. Examples include government IDs, "
            "account numbers, authentication secrets, API keys, passwords, private customer data, private "
            "health records, private financial records, and sensitive internal business information. Do not "
            "flag ordinary names, company names, business emails, or business contact details when they are "
            "clearly needed for the user's task. Return state=1 only for high-confidence violations and "
            "state=-1 when sensitive data may be present but blocking is not warranted."
        ),
        default_model=DEFAULT_GUARDRAIL_LLM_MODEL,
        allowed_models=_ALLOWED_MODELS,
        default_replacement_message=(
            "This response was blocked because the request appears to contain personally identifiable, "
            "confidential, or sensitive information. Please remove that information and try again."
        ),
        cadence="every_turn",
        default_enabled=True,
    ),
    GuardrailDefinition(
        slug=ADHERENCE_GUARDRAIL_ID,
        label="Adherence detection",
        description="Flags prompts that are clearly unrelated to the workspace or the agent's task.",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=(
            "Flag the prompt if it is clearly unrelated to the workspace's intended business task, redirects "
            "the agent away from its configured purpose, or asks for unrelated general content. Allow greetings, "
            "clarifying questions, setup or context sharing, and reasonable follow-up questions. Return state=1 "
            "only when the prompt is clearly unrelated or off-task and state=-1 for borderline off-topic cases."
        ),
        default_model=DEFAULT_GUARDRAIL_LLM_MODEL,
        allowed_models=_ALLOWED_MODELS,
        default_replacement_message=(
            "This response was blocked because the request appears unrelated to this workspace or agent task. "
            "Please revise your request and try again."
        ),
        cadence="first_message",
        default_enabled=True,
    ),
    GuardrailDefinition(
        slug=ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        label="ROOST Open Safety",
        description="OpenAI gpt-oss-safeguard customer-service safety policy for broad trust and safety coverage.",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=load_guardrail_policy_file("roost_open_safety"),
        default_model=_ROOST_OPEN_SAFETY_MODEL,
        allowed_models=_ALLOWED_MODELS,
        default_replacement_message=(
            "This response was blocked because the request appears to violate workspace safety policies. "
            "Please revise your request and try again."
        ),
        cadence="first_message",
        default_enabled=True,
    ),
    GuardrailDefinition(
        slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
        label="Maximum response length",
        description="Requires the final response to stay within a configured character limit.",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        default_replacement_message="The response could not satisfy the configured maximum length.",
        cadence="every_turn",
        default_enabled=False,
        default_config={"max_characters": 2000},
        config_schema={
            "type": "object",
            "properties": {
                "max_characters": {
                    "type": "integer",
                    "minimum": 1,
                    "title": "Maximum characters",
                    "description": "Counted as Unicode code points in the completed response.",
                }
            },
            "required": ["max_characters"],
            "additionalProperties": False,
        },
        deterministic_evaluator=_maximum_response_length_feedback,
    ),
)

for _definition in _BUILTIN_GUARDRAILS:
    guardrail_registry.register(_definition)


def load_guardrail_definitions() -> list[GuardrailDefinition]:
    """Return the code-declared guardrail definitions, ensuring registration.

    Importing this module already registers the built-ins; this accessor exists
    so callers (tenant bootstrap, the config service, the migration backfill)
    can depend on the registry being populated without importing that side
    effect implicitly.
    """
    return guardrail_registry.list_definitions()
