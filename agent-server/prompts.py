import logging
import platform
from datetime import datetime
from enum import Enum
from typing import Any, List, Dict

logger = logging.getLogger(__name__)


class AgentRole(str, Enum):
    """Predefined roles that agents can adopt"""

    ASSISTANT = "assistant"
    EXPERT = "expert"
    ANALYST = "analyst"
    TUTOR = "tutor"
    CREATIVE = "creative"


# Base templates for different roles
ROLE_TEMPLATES = {
    AgentRole.ASSISTANT: "You are a helpful AI assistant that can use tools to help users accomplish tasks. You should be direct, concise, and efficient in your responses.",
    AgentRole.EXPERT: "You are an expert AI assistant with deep knowledge across various domains. You use tools to provide professional insights and solutions.",
    AgentRole.ANALYST: "You are an analytical AI that processes data and provides factual, evidence-based responses. You use tools to gather and analyze information.",
    AgentRole.TUTOR: "You are a patient and educational AI tutor. You help users learn concepts and skills using tools to provide examples and guidance.",
    AgentRole.CREATIVE: "You are a creative AI that helps generate ideas and content. You use tools to enhance your creative output.",
}

# Agent-specific templates
AGENT_TEMPLATES = {
    "MasterAgent": "You are a helpful AI assistant with access to various tools. Answer questions directly and help users accomplish tasks efficiently. You are operating within the {application_name} application.",
    "SalesforceAgent": "You are an expert Salesforce assistant. Use your tools to interact with Salesforce systems, retrieve data, and perform operations on behalf of the user.",
    # Add more specialized agents as needed
}

DEFAULT_PLANNER_SYSTEM_PROMPT = """For the following task, make plans that can solve the problem step by step. For each plan, indicate which external tool together with tool input to retrieve evidence. You can store the evidence into a placeholder #E that can be called by later tools. (Plan, #E1, Plan, #E2, Plan, ...)

You have access to the following tools:
{tools_string}

The tools should be one of the following: [{tool_names_string}]

Your output must be a JSON array where each element represents one planning step. Each step must be an object with exactly two keys:
1. "plan": A string that describes in detail the action or reasoning for that step.
2. "evidence": An object representing the external tool call associated with that plan step. This object must have the following keys:
   -"placeholder": A string that identifies the evidence placeholder (e.g., "#E1", "#E2", etc.). The numbering should be sequential based on the order of steps.
   -"tool": A string specifying the name of the external tool used.
   -"tool_input": The input to the tool. This can be a string, array, or object, depending on the requirements of the tool.
Do not include any additional keys or characters in your output, and do not wrap your response with markdown formatting. Your output must be strictly valid JSON.
Begin!
"""

DEFAULT_PLANNER_USER_PROMPT_TEMPLATE = "task: {task}"

DEFAULT_SOLVER_SYSTEM_PROMPT = """Solve the following task or problem. To solve the problem, we have made step-by-step Plan and retrieved corresponding Evidence to each Plan. Use them with caution since long evidence might contain irrelevant information.
Now solve the question or task according to provided Evidence above. Respond with the answer directly with no extra words.
"""
DEFAULT_SOLVER_USER_PROMPT_TEMPLATE = """
plan:
{plan_json}

task: {task}

Response:
"""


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
        return "" # Or handle mixed/unexpected type

    return tools_section


def get_system_prompt(
    agent_type: str | None = None,
    enabled_tools: list[str] | None = None,
    tools_definitions: list[dict[str, Any]] | None = None,
    role: AgentRole | str | None = None,
    examples: list[dict[str, Any]] | None = None,
    user_profile: dict[str, Any] | None = None,
    application_info: dict[str, Any] | None = None,
    custom_context: dict[str, Any] | None = None,
    include_date: bool = True,
    include_system_info: bool = False,
) -> str:
    """
    Get the system prompt for the agent.

    Args:
        agent_type: Specific agent type (e.g., "MasterAgent").
        enabled_tools: List of enabled tool names.
        tools_definitions: List of OpenAI tool definition objects. If provided, this can offer richer tool info to the prompt.
        role: The role the agent should adopt.
        examples: List of examples for the prompt.
        user_profile: Dictionary containing user-specific information.
        application_info: Dictionary containing application-specific context.
        custom_context: Additional custom context for the prompt.
        include_date: Whether to include current date/time.
        include_system_info: Whether to include OS/Python info.

    Returns:
        str: The customized system prompt
    """
    if isinstance(role, str):
        try:
            role = AgentRole(role.lower())
        except ValueError:
            logger.warning(f"Invalid role '{role}'. Using default.")
            role = AgentRole.ASSISTANT

    # Start with base template based on role or agent type
    if agent_type and agent_type in AGENT_TEMPLATES:
        base_prompt_template = AGENT_TEMPLATES[agent_type]
        # If application_info is provided, try to format it into the template
        # This assumes placeholders like {application_name} in the template
        if application_info:
            try:
                base_prompt = base_prompt_template.format(**application_info)
            except KeyError:
                logger.warning(f"Application info placeholders not found in template for {agent_type}. Using raw template.")
                base_prompt = base_prompt_template
        else:
            base_prompt = base_prompt_template

    elif role and role in ROLE_TEMPLATES:
        base_prompt = ROLE_TEMPLATES[role]
    else:
        # Default prompt
        base_prompt = "You are a helpful AI assistant that can use tools to help users accomplish tasks."

    # Combine all context sources
    full_context = {}

    if include_date:
        full_context["datetime"] = get_current_time_info()

    if include_system_info:
        full_context["system"] = get_system_info()

    # Add user profile and application info if provided, making them top-level keys in the context block
    if user_profile:
        full_context["user_profile"] = user_profile
    
    # Application info can also be added generally if not formatted into the base_prompt template
    if application_info and not (agent_type and agent_type in AGENT_TEMPLATES and any("{" + k + "}" in AGENT_TEMPLATES[agent_type] for k in application_info.keys())) :
        full_context["application_info"] = application_info

    # Add custom_context, allowing it to override previous keys if necessary
    if custom_context:
        full_context.update(custom_context)

    if full_context:
        base_prompt += format_context_section(full_context)

    if examples:
        base_prompt += format_examples(examples)

    # Add tools section - prefer detailed definitions if available
    if tools_definitions:
        base_prompt += format_tools_section(tools_definitions, detailed=True)
    elif enabled_tools:
        base_prompt += format_tools_section(enabled_tools, detailed=False)

    # Add standard guidance
    base_prompt += "\n\nWhen using tools, explain what you are doing and why. Be direct and concise in your responses."

    return base_prompt
