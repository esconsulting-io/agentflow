"""
Reasoning capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""

import re
from collections.abc import AsyncGenerator
from typing import Any

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.llm.openai_utils import convert_to_openai_messages
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.prompts.utils import format_conversation_history

logger = get_logger()


@tool(
    agent=MASTER_AGENT_NAME,
    tags=["reasoning", "capability"],
    group="Agent Capabilities",
    icon="light_bulb",
    description="Perform step-by-step reasoning and analysis for complex problems",
)
async def reasoning(
    query: str,
    plan_steps: list[str] | None = None,
    conversation_history: list[dict] | None = None,
    agent_name: str | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """Perform step-by-step reasoning and analysis with detailed progress tracking."""

    # Get agent for reasoning configuration
    from main import agent_registry

    agent = agent_registry.get(agent_name) if agent_name else None

    # Note: Capability enable/disable settings only affect automatic execution in base_agent.py
    # When tools are called directly by LLM, they should always be available
    if not agent:
        yield {"error": "No agent available for reasoning"}
        return

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        normalized_history = convert_to_openai_messages(conversation_history)
        conversation_text = format_conversation_history(normalized_history[-5:])

    # Get reasoning configuration
    reasoning_config = agent.config.reasoning_config
    llm_config = reasoning_config.llm_config if reasoning_config else {}

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(
            f"Applying LLM config override to reasoning: {llm_config_override}"
        )
        llm_config.update(llm_config_override)

    # Add response format for JSON parsing
    llm_config["response_format"] = {"type": "json_object"}

    # Get prompt template
    from framework.prompts.system_prompts import DEFAULT_REASONING_PROMPT

    prompt_template = (
        reasoning_config.prompt_template
        if reasoning_config and reasoning_config.prompt_template
        else DEFAULT_REASONING_PROMPT
    )

    # Prepare LLM messages
    system_prompt = agent.system_prompt
    plan_context = ""
    if plan_steps:
        plan_context = "\n\nPlan Steps to consider:\n" + "\n".join(
            [f"{i+1}. {step}" for i, step in enumerate(plan_steps)]
        )

    reasoning_task_description = f"User Query to reason about:\n{query}\n\nConversation History:\n{conversation_text}{plan_context}"
    user_content = reasoning_task_description + "\n\n" + prompt_template

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    # Ensure required keys exist by falling back to agent defaults when missing
    try:
        agent_llm_defaults = agent.config.llm_config or {}
    except Exception:
        agent_llm_defaults = {}
    if "model" not in llm_config and agent_llm_defaults.get("model"):
        llm_config["model"] = agent_llm_defaults["model"]
    if "temperature" not in llm_config and "temperature" in agent_llm_defaults:
        llm_config["temperature"] = agent_llm_defaults["temperature"]

    # Create LLM call params for streaming
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=True)

    # Call LLM service with streaming enabled
    completion_stream = await agent.llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=True,
        reasoning_effort=kwargs.get("reasoning_effort"),
    )

    # Stream and collect response with intelligent content extraction
    response_content = ""
    scenario_detected = False
    has_reasoning_steps = None
    streamed_content = ""

    try:
        if completion_stream is not None:
            async for chunk in completion_stream:  # type: ignore
                if chunk.choices and chunk.choices[0].delta.content:
                    chunk_content = chunk.choices[0].delta.content
                    response_content += chunk_content

                    # Try to detect scenario if not already detected
                    if not scenario_detected:
                        # Look for reasoning_steps field in the accumulated JSON
                        if '"reasoning_steps"' in response_content:
                            has_reasoning_steps = True
                            scenario_detected = True
                            logger.debug(
                                f"Reasoning scenario detected: has_reasoning_steps={has_reasoning_steps}"
                            )
                        elif (
                            '"conclusions"' in response_content
                            and '"reasoning_steps"' not in response_content
                        ):
                            has_reasoning_steps = False
                            scenario_detected = True
                            logger.debug(
                                "Reasoning scenario detected: direct conclusions only"
                            )

                    # If scenario detected, extract and stream relevant content
                    if scenario_detected:
                        if has_reasoning_steps:
                            # For reasoning scenario, stream reasoning content as it arrives
                            if '"reasoning_steps"' in response_content:
                                # Try to extract current reasoning content, even if incomplete
                                steps_start = response_content.find('"reasoning_steps"')
                                if steps_start != -1:
                                    # Find the start of the array
                                    array_start = response_content.find(
                                        "[", steps_start
                                    )
                                    if array_start != -1:
                                        # Extract everything after the opening bracket
                                        current_reasoning_content = response_content[
                                            array_start + 1 :
                                        ]
                                        # Clean up by removing quotes and JSON formatting
                                        cleaned_content = (
                                            current_reasoning_content.replace(
                                                '"', ""
                                            ).replace("\\n", "\n")
                                        )
                                        # Remove JSON closing elements if they exist
                                        cleaned_content = re.sub(
                                            r'\]\s*,\s*"key_insights".*',
                                            "",
                                            cleaned_content,
                                        )
                                        cleaned_content = re.sub(
                                            r'\]\s*,?\s*"?\w*"?\s*:\s*[}\]]*$',
                                            "",
                                            cleaned_content,
                                        )
                                        cleaned_content = cleaned_content.strip()

                                        # Stream only the new part
                                        if len(cleaned_content) > len(streamed_content):
                                            new_content = cleaned_content[
                                                len(streamed_content) :
                                            ]
                                            streamed_content = cleaned_content
                                            if new_content.strip():
                                                # Yield the streaming content
                                                yield new_content
                        else:
                            # Extract conclusions content as it streams in
                            conclusions_match = re.search(
                                r'"conclusions":\s*"((?:[^"\\]|\\.)*)(?:"|\Z)',
                                response_content,
                                re.DOTALL,
                            )
                            if conclusions_match:
                                full_conclusions_content = conclusions_match.group(1)
                                # Clean up escape sequences
                                cleaned_conclusions = (
                                    full_conclusions_content.replace('\\"', '"')
                                    .replace("\\n", "\n")
                                    .strip()
                                )

                                # Stream only the new part
                                if len(cleaned_conclusions) > len(streamed_content):
                                    new_content = cleaned_conclusions[
                                        len(streamed_content) :
                                    ]
                                    streamed_content = cleaned_conclusions
                                    if new_content.strip():
                                        # Yield the streaming content
                                        yield new_content
                    # Note: We don't stream raw chunks before scenario detection

    except Exception as e:
        logger.error(f"Error streaming reasoning response: {e}")
        response_content = ""

    # The Tool class will aggregate the chunks. We don't yield the final result here.
