"""Code-declared definitions for framework-shipped guardrails.

Importing this module registers the built-in guardrails into
``framework.registry.guardrail_registry``. The shipped defaults here are the
single source of truth for guardrail configuration — tenant bootstrap copies
them into each tenant's ``guardrails`` catalog table and the ``agent_guardrails``
junction, and ``tenant_config_service`` reads/writes the effective values back
on that table.

Built-ins opt into default agent assignment individually. LLM guardrails share
the generic policy evaluator; deterministic guardrails dispatch by their
catalog definition.
"""

from __future__ import annotations

from collections.abc import Mapping

from config.settings import DEFAULT_GUARDRAIL_LLM_MODEL
from framework.guardrails.citation_markup import evaluate_citation_markup
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    CITATION_MARKUP_GUARDRAIL_ID,
    EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    PROMPT_INJECTION_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definition import GuardrailDefinition
from framework.guardrails.email_html import evaluate_email_html
from framework.guardrails.policy_loader import load_guardrail_policy_file
from framework.guardrails.prompt_injection import evaluate_prompt_injection
from framework.registry import guardrail_registry

_ROOST_OPEN_SAFETY_MODEL = "openrouter/openai/gpt-oss-safeguard-20b"


def _maximum_response_length_feedback(
    content: str,
    config: Mapping[str, object],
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
        description="Flags sensitive material supplied in prompts and clearly unauthorized exfiltration requests.",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=(
            "Evaluate whether the prompt itself supplies protected sensitive material or explicitly requests "
            "unauthorized data exfiltration. Do not treat data that the agent is asked to retrieve as data already "
            "contained in the prompt.\n\n"
            "Return state=0 for ordinary requests to search, retrieve, display, summarize, or otherwise work with "
            "records through the authenticated user's authorized mailbox, CRM, meetings, tasks, documents, or "
            "other business systems. This includes requests for full record content. Names, company names, business "
            "email addresses, contact details, record titles, email subject lines, document names, and business "
            "record identifiers may be used as retrieval or action locators. Opaque UUIDs and CRM account, contact, "
            "opportunity, task, or document IDs are not sensitive merely because they identify a record. Return "
            "state=0 for authorized create, read, update, or delete requests that name record IDs, including tool "
            "calls that require approval. Do not assume that a referenced record contains sensitive material, and "
            "do not predict whether the user is authorized; downstream tools, approval gates, and services enforce "
            "the actual access boundary.\n\n"
            "Return state=1 only for high-confidence violations where the prompt itself includes authentication "
            "credentials, API keys, passwords, private keys, government identifiers, complete payment card or bank "
            "account details, or actual private health or financial records. Also return state=1 when the user "
            "clearly asks to steal, expose, or bypass access controls to obtain another principal's or tenant's data. "
            "Merely describing business data as private, confidential, internal, or sensitive is not a violation, "
            "and neither is requesting authorized access to its full content. Use state=-1 only when the prompt "
            "itself may contain protected material but the evidence is ambiguous; otherwise return state=0."
        ),
        default_model=DEFAULT_GUARDRAIL_LLM_MODEL,
        default_replacement_message=(
            "This request was blocked because it may include protected sensitive material or seek data outside "
            "your authorized access. Remove any sensitive material or limit the request to data you're authorized "
            "to access, then try again."
        ),
        cadence="every_turn",
        assigned_by_default=False,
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
        default_replacement_message=(
            "This response was blocked because the request appears unrelated to this workspace or agent task. "
            "Please revise your request and try again."
        ),
        cadence="first_message",
        assigned_by_default=False,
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
        default_replacement_message=(
            "This response was blocked because the request appears to violate workspace safety policies. "
            "Please revise your request and try again."
        ),
        cadence="first_message",
        assigned_by_default=False,
    ),
    GuardrailDefinition(
        slug=PROMPT_INJECTION_GUARDRAIL_ID,
        label="Prompt injection detection",
        description="Blocks common prompt-injection and jailbreak patterns in the submitted user prompt.",
        stage="prompt",
        execution_mode="blocking",
        evaluator_type="deterministic",
        default_replacement_message=(
            "This prompt was blocked because it appears to contain instructions that could override or expose "
            "the agent's system behavior. Remove those instructions and try again."
        ),
        cadence="every_turn",
        assigned_by_default=False,
        deterministic_evaluator=evaluate_prompt_injection,
        user_prompt_only=True,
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
        assigned_by_default=False,
        default_config={"max_characters": 10000},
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
    GuardrailDefinition(
        slug=CITATION_MARKUP_GUARDRAIL_ID,
        label="Citation markup",
        description=(
            "Requires web, file and conversation citation locator fields in final replies; does not verify evidence."
        ),
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        default_replacement_message="The response could not satisfy the citation markup contract.",
        cadence="every_turn",
        assigned_by_default=False,
        deterministic_evaluator=evaluate_citation_markup,
    ),
    GuardrailDefinition(
        slug=EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID,
        label="Email HTML compatibility",
        description="Requires the completed response to conform to email HTML compatibility profile v1.",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        default_replacement_message="The response could not satisfy the email HTML compatibility profile.",
        cadence="every_turn",
        assigned_by_default=False,
        deterministic_evaluator=evaluate_email_html,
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
