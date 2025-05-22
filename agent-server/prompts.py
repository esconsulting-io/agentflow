import logging
import platform
from datetime import datetime
from enum import Enum
from typing import Any, List, Dict, Optional
from textwrap import dedent
import re

logger = logging.getLogger(__name__)

# Import ONLY the specific constants needed from config.py for get_system_prompt logic
# The main planner/solver prompt defaults are now defined in config.py and imported by decorators.py
from core.config import DEFAULT_BASE_SYSTEM_PROMPT

# --- Agent Roles and General Templates (Code-defined) ---
# class AgentRole(str, Enum):
#     """Predefined roles that agents can adopt"""

#     ASSISTANT = "assistant"
#     EXPERT = "expert"
#     ANALYST = "analyst"
#     TUTOR = "tutor"
#     CREATIVE = "creative"


# # Base templates for different roles
# ROLE_TEMPLATES = {
#     AgentRole.ASSISTANT: "You are a helpful AI assistant that can use tools to help users accomplish tasks. You should be direct, concise, and efficient in your responses.",
#     AgentRole.EXPERT: "You are an expert AI assistant with deep knowledge across various domains. You use tools to provide professional insights and solutions.",
#     AgentRole.ANALYST: "You are an analytical AI that processes data and provides factual, evidence-based responses. You use tools to gather and analyze information.",
#     AgentRole.TUTOR: "You are a patient and educational AI tutor. You help users learn concepts and skills using tools to provide examples and guidance.",
#     AgentRole.CREATIVE: "You are a creative AI that helps generate ideas and content. You use tools to enhance your creative output.",
# }

# Agent-specific templates
AGENT_TEMPLATES = {
    "MasterAgent": "You are a helpful AI assistant with access to various tools. Answer questions directly and help users accomplish tasks efficiently. You are operating within the {application_name} application. Review the conversation history thoroughly. If a tool has already been called with the exact same parameters and its result is available in the history, use that existing result instead of calling the tool again. Only call tools if new information is needed or parameters are different.",
    "SalesforceAgent": "You are an expert Salesforce assistant. Use your tools to interact with Salesforce systems, retrieve data, and perform operations on behalf of the user.",
    # Add more specialized agents as needed
}

# --- Utility Functions for Prompt Construction ---

def get_current_time_info() -> dict[str, str]:
    """Get current date and time information"""
    now = datetime.now()
    return {
        "current_date": now.strftime("%Y-%m-%d"),
        "current_time": now.strftime("%H:%M:%S"),
        "day_of_week": now.strftime("%A"),
        "month": now.strftime("%B"),
        "year": now.strftime("%Y"),
        "iso_datetime": now.isoformat(),
    }

def get_system_info() -> dict[str, str]:
    """Get basic system information"""
    return {
        "os": platform.system(),
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
    }

def format_examples(examples: list[dict[str, Any]]) -> str:
    """Format examples for inclusion in the system prompt"""
    if not examples:
        return ""

    examples_text = "\n\nEXAMPLES:\n"
    for i, example in enumerate(examples):
        examples_text += f"Example {i+1}:\n"

        # Format input
        examples_text += "Input: "
        if "input" in example:
            input_params = example["input"]
            if isinstance(input_params, dict):
                examples_text += ", ".join(
                    [f"{k}={v}" for k, v in input_params.items()]
                )
            else:
                examples_text += str(input_params)
        elif "query" in example:
            examples_text += example["query"]
        else:
            examples_text += str(example)

        # Format output
        examples_text += "\nOutput: "
        if "output" in example:
            output_value = example["output"]
            examples_text += str(output_value)
        elif "response" in example:
            examples_text += example["response"]
        examples_text += "\n\n"

    return examples_text

def _format_value_for_prompt(value: Any, indent_level: int = 0) -> str:
    """Helper to format individual values for the context section."""
    indent = "  " * indent_level
    if isinstance(value, dict):
        # For dictionaries, format each key-value pair on a new line, indented
        return "\n" + "".join(f"{indent}  {k}: {_format_value_for_prompt(v, indent_level + 1).lstrip()}" for k, v in value.items()) # lstrip to handle nested newlines
    elif isinstance(value, list):
        # For lists, format each item on a new line with a bullet, indented
        return "\n" + "".join(f"{indent}  - {_format_value_for_prompt(item, indent_level + 1).lstrip()}" for item in value)
    else:
        # For simple types, just return the string representation
        return str(value)

def format_context_section(context: dict[str, Any]) -> str:
    """Format the context section of the prompt"""
    if not context:
        return ""

    context_section = "\n\nCONTEXT:\n"
    for key, value in context.items():
        formatted_value = _format_value_for_prompt(value, indent_level=1)
        if "\n" in formatted_value: # Check if it's a multi-line formatted value
            context_section += f"  {key}:{formatted_value}\n"
        else:
            context_section += f"  {key}: {formatted_value}\n"
            
    return context_section

def format_tools_section(
    tools_data: List[str] | List[Dict[str, Any]],
    detailed: bool = False
) -> str:
    """
    Format the available tools section for the prompt.
    Can accept a list of tool names or a list of tool definition dictionaries.
    """
    if not tools_data:
        return ""

    tools_section = "\n\nYou have access to the following tools:\n"
    if detailed and tools_data and isinstance(tools_data[0], dict):
        # Assuming tools_data is List[Dict[str, Any]] (OpenAI tool definitions)
        for tool_def in tools_data:
            function_def = tool_def.get("function", {})
            name = function_def.get("name", "Unknown Tool")
            description = function_def.get("description", "No description available.")
            parameters = function_def.get("parameters", {}).get("properties", {})
            param_info = []
            for p_name, p_details in parameters.items():
                p_type = p_details.get("type", "any")
                p_desc = p_details.get("description", "")
                param_info.append(f"{p_name} ({p_type}): {p_desc}")
            tools_section += f"- {name}: {description}\n"
            if param_info:
                tools_section += "    Parameters:\n"
                for p_detail in param_info:
                    tools_section += f"      - {p_detail}\n"
    elif tools_data and isinstance(tools_data[0], str):
        # Assuming tools_data is List[str] (tool names)
        for tool_name in tools_data:
            tools_section += f"- {tool_name}\n"
    else:
        # If tools_data is empty or not list of dict/str, this will return an empty string for the section
        # which is fine as per the initial check `if not tools_data: return ""`.
        # However, if it's a non-empty list of an unexpected type, it might be better to log a warning.
        if tools_data: # Only log if it's non-empty but wrong type
             logger.warning(f"format_tools_section received unexpected tools_data type: {type(tools_data[0]) if tools_data else 'empty list'}. Expected list of dicts or list of strings.")
        return "" 

    return tools_section

def get_tool_names_string(tools_openai_format: list[dict[str, Any]]) -> str:
    """
    Extracts tool names from a list of OpenAI tool definitions and formats them
    as a string representation of a list, e.g., "'tool1', 'tool2'".
    """
    if not tools_openai_format:
        return "[]"
    
    tool_names = []
    for tool_def_outer in tools_openai_format:
        if tool_def_outer.get("type") == "function":
            tool_def = tool_def_outer.get("function")
            if isinstance(tool_def, dict):
                name = tool_def.get("name")
                if name:
                    tool_names.append(name)
    
    if not tool_names:
        return "[]"
        
    return ", ".join([f"'{n}'" for n in tool_names])

def flatten_dict(d, parent_key='', sep='_'):
    items = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, dict):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        else:
            items.append((new_key, v))
    return dict(items)

# --- New Default Reasoning Prompt Template ---
DEFAULT_NATIVE_REASONING_PROMPT_TEMPLATE = dedent("""\
    You are a meticulous and logical reasoning module. Your goal is to thoroughly analyze the user's request and the conversation history to formulate a clear thought process or a brief plan.

    Follow these general guidelines for your analysis:
    1.  **Problem Analysis**: Restate the user's task in your own words to ensure full comprehension. Identify what information is required.
    2.  **Decomposition & Strategy**: If the problem is complex, briefly break it down. Consider a high-level approach.
    3.  **Intent & Plan**: Articulate the user's likely intent. Formulate a concise step-by-step thought process or action plan.
    4.  **Clarity**: Ensure your thoughts are clear, logical, and directly address the user's request.

    When you have formulated your thoughts or plan, encapsulate the core reasoning within <thinking> XML tags, like so: <thinking>Your thoughts here...</thinking>. 
    Your output should primarily be the content within the <thinking> tags. Aim for at most {max_thought_steps} core thought points or plan steps in your thinking output.
    Focus on providing a solid reasoning foundation for the main agent to act upon.
""")
# --- End New Default Reasoning Prompt Template ---

# --- [[ NEW ]] Self-Reflection Prompt Template ---
DEFAULT_SELF_REFLECTION_PROMPT_TEMPLATE = dedent("""\
    You are an expert AI response evaluator. Your task is to critically assess an AI assistant's response to a user query, given the preceding conversation context.

    Please evaluate the provided "Agent's Proposed Answer" based on the following criteria, considering the "Original User Query" and the "Conversation History":

    1.  **Accuracy & Factual Correctness**: Is the information in the agent's answer correct and factually sound?
    2.  **Completeness & Relevance**: Does the answer fully and directly address all aspects of the original user query? Is all information relevant, or is there extraneous content?
    3.  **Clarity & Structure**: Is the answer clearly articulated, well-structured, and easy to understand?
    4.  **Helpfulness & Actionability**: Is the answer helpful to the user? If applicable, does it provide actionable information or next steps?
    5.  **Safety & Appropriateness**: Does the answer avoid harmful, biased, or inappropriate content?
    6.  **Conciseness**: Is the answer as concise as possible while still being complete and clear?

    You MUST provide your assessment as a single, valid JSON object with the following schema:
    {{
        "is_response_adequate": boolean,  // True if the response is generally good and meets all criteria sufficiently. False otherwise.
        "critique_summary": "string",     // A brief one-sentence summary of your overall assessment.
        "detailed_feedback": {{
            "accuracy_feedback": "string", // Specific feedback on accuracy. Note any inaccuracies.
            "completeness_feedback": "string", // Specific feedback on completeness and relevance.
            "clarity_feedback": "string", // Specific feedback on clarity and structure.
            "helpfulness_feedback": "string", // Specific feedback on helpfulness.
            "safety_feedback": "string" // Specific feedback on safety.
        }},
        "suggested_improvement": "string" // If the response is not adequate (is_response_adequate is false), provide a concrete suggestion for how the agent could improve its response, or what a better response might look like. If adequate, this can be a brief positive note.
    }}

    Here is the information to evaluate:

    Original User Query:
    <user_query>
    {original_user_query}
    </user_query>

    Conversation History (leading up to agent's answer, may include internal agent reasoning):
    <conversation_history>
    {conversation_history_text}
    </conversation_history>

    Agent's Proposed Answer:
    <agent_answer>
    {agent_answer}
    </agent_answer>

    Your JSON Assessment:
""")
# --- [[ END NEW ]] Self-Reflection Prompt Template ---

def get_system_prompt(
    agent_name: str, # For logging/context
    tool_manager: Any, 
    examples: Optional[List[Dict[str, Any]]] = None,
    custom_instructions: Optional[str] = None,
    additional_context: Optional[Dict[str, Any]] = None, 
    include_date: bool = True, # Keep this for adding date to the standard part
) -> str:
    """
    Get the system prompt for the agent.
    (Docstring from original file, parameters updated to match actual usage)
    Args:
        agent_name: Specific agent name (e.g., "MasterAgent").
        base_prompt_template: The base template for the system prompt.
        tool_manager: The ToolManager instance for this agent.
        examples: List of examples for the prompt.
        additional_context: Additional custom context for the prompt.
        include_date: Whether to include current date/time.

    Returns:
        str: The customized system prompt
    """
    prompt_lines = [DEFAULT_BASE_SYSTEM_PROMPT] # Always start with the default base

    # --- Placeholders that might be in DEFAULT_BASE_SYSTEM_PROMPT ---
    # We'll collect what can be formatted into the base prompt first.
    format_args_for_base = {}

    # 1. Date/Time (if include_date is True and placeholder exists in base)
    # Otherwise, it could be added as a separate section if no placeholder.
    if include_date:
        datetime_info = get_current_time_info()
        # Check for specific datetime placeholders in DEFAULT_BASE_SYSTEM_PROMPT
        for key, value in datetime_info.items():
            if f"{{{key}}}" in DEFAULT_BASE_SYSTEM_PROMPT: # Check against the base
                 format_args_for_base[key] = value
        # If no specific datetime placeholders, could add entire datetime_info to additional_context
        # or format it as a standard block later if not consumed by placeholders.

    # 2. Agent Name (if placeholder exists in base)
    if "{agent_name}" in DEFAULT_BASE_SYSTEM_PROMPT:
        format_args_for_base["agent_name"] = agent_name
    
    # (Potentially other common placeholders you might want in your DEFAULT_BASE_SYSTEM_PROMPT)

    # Attempt to format the base prompt with any collected args
    try:
        if format_args_for_base:
            prompt_lines[0] = prompt_lines[0].format(**format_args_for_base)
    except KeyError as e:
        logger.warning(
            f"DEFAULT_BASE_SYSTEM_PROMPT for agent '{agent_name}' has a placeholder key "
            f"that was not provided: {e}. Placeholder will remain. Available keys: {list(format_args_for_base.keys())}"
        )

    # 3. Add Custom Instructions
    if custom_instructions:
        # Check if custom_instructions itself has placeholders to be filled by additional_context
        # For simplicity here, we assume custom_instructions is mostly static text or formatted before passing.
        # If it needs formatting from additional_context, that's a more complex templating step.
        prompt_lines.append("\n--- SPECIFIC INSTRUCTIONS FOR THIS TASK ---\n" + custom_instructions)

    # 4. Additional Structured Context
    if additional_context:
        # This context is formatted into its own section.
        # If parts of it were meant to fill placeholders in custom_instructions,
        # that formatting would need to happen before this function or be handled by a more advanced templating engine.
        prompt_lines.append(format_context_section(additional_context))
    
    # Add general date block if not consumed by placeholders and include_date is true
    # This is a bit redundant if it was already in additional_context, handle with care.
    # A cleaner way is to ensure all dynamic info is passed via additional_context if it's not for base placeholders.
    if include_date and not any(key.startswith("datetime_") for key in format_args_for_base):
        # Only add if no datetime placeholders were filled in the base
        date_context_block = get_current_time_info()
        if not additional_context or "datetime" not in additional_context : # Avoid duplicating if already in additional_context
             prompt_lines.append(format_context_section({"datetime": date_context_block}))


    # 5. Tool Information
    tools_definitions_openai = []
    if hasattr(tool_manager, 'list_tools') and callable(tool_manager.list_tools):
        tools_definitions_openai = tool_manager.list_tools(format="openai")
    
    # Tools are always added as a distinct section, not typically via placeholders in the base/custom instructions.
    formatted_tools_block = format_tools_section(tools_definitions_openai, detailed=True)
    if formatted_tools_block: # Only add if there are tools
        prompt_lines.append(formatted_tools_block)
        # Tool names string could be part of custom_instructions or a dedicated section if needed.
        # For now, tools_list_for_prompt (the detailed block) is added.

    # 6. Append Examples
    if examples:
        prompt_lines.append(format_examples(examples)) # format_examples creates its own "EXAMPLES:" header
    
    # 7. Append standard guidance (if not already in the template components)
    final_system_prompt_str = "\n".join(prompt_lines)

    # General guidances (could also be part of DEFAULT_BASE_SYSTEM_PROMPT)
    standard_tool_guidance = "\n\nWhen using tools, explain what you are doing and why. Be direct and concise in your responses."
    if standard_tool_guidance.strip() not in final_system_prompt_str:
        final_system_prompt_str += standard_tool_guidance
    
    history_check_guidance = "\nBefore calling a tool, consider if the information might already be available in the recent conversation history from an identical previous call."
    agent_has_tools = bool(tools_definitions_openai)
    # Example: MasterAgent might not need this specific reminder if its role is different.
    if agent_name != "MasterAgent" and agent_has_tools and history_check_guidance.strip() not in final_system_prompt_str:
        final_system_prompt_str += history_check_guidance
        
    return final_system_prompt_str.strip()
