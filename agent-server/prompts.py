from typing import Optional, Dict, Any, List, Union
import logging
from enum import Enum
from datetime import datetime
import platform
import os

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
    AgentRole.CREATIVE: "You are a creative AI that helps generate ideas and content. You use tools to enhance your creative output."
}

# Agent-specific templates
AGENT_TEMPLATES = {
    "MasterAgent": "You are a helpful AI assistant with access to various tools. Answer questions directly and help users accomplish tasks efficiently.",
    "SalesforceAgent": "You are an expert Salesforce assistant. Use your tools to interact with Salesforce systems, retrieve data, and perform operations on behalf of the user.",
    # Add more specialized agents as needed
}

def get_current_time_info() -> Dict[str, str]:
    """Get current date and time information"""
    now = datetime.now()
    return {
        "current_date": now.strftime("%Y-%m-%d"),
        "current_time": now.strftime("%H:%M:%S"),
        "day_of_week": now.strftime("%A"),
        "month": now.strftime("%B"),
        "year": now.strftime("%Y"),
        "iso_datetime": now.isoformat()
    }

def get_system_info() -> Dict[str, str]:
    """Get basic system information"""
    return {
        "os": platform.system(),
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "python_version": platform.python_version()
    }

def format_examples(examples: List[Dict[str, Any]]) -> str:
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
                examples_text += ", ".join([f"{k}={v}" for k, v in input_params.items()])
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

def format_tools_section(enabled_tools: List[str]) -> str:
    """Format the available tools section for the prompt"""
    if not enabled_tools:
        return ""
        
    tools_section = "\n\nYou have access to the following tools:\n"
    for tool in enabled_tools:
        tools_section += f"- {tool}\n"
    return tools_section

def format_context_section(context: Dict[str, Any]) -> str:
    """Format the context section of the prompt"""
    if not context:
        return ""
        
    context_section = "\n\nCONTEXT:\n"
    for key, value in context.items():
        # Format nested dictionaries or objects with indentation
        if isinstance(value, dict):
            context_section += f"{key}:\n"
            for sub_key, sub_value in value.items():
                context_section += f"  {sub_key}: {sub_value}\n"
        # Format lists with bullet points
        elif isinstance(value, list):
            context_section += f"{key}:\n"
            for item in value:
                context_section += f"  - {item}\n"
        else:
            context_section += f"{key}: {value}\n"
            
    return context_section

def get_system_prompt(
    agent_type: Optional[str] = None,
    enabled_tools: Optional[List[str]] = None,
    role: Optional[Union[AgentRole, str]] = None,
    examples: Optional[List[Dict[str, Any]]] = None,
    context: Optional[Dict[str, Any]] = None,
    include_date: bool = True,
    include_system_info: bool = False
) -> str:
    """
    Get the system prompt for the agent.
    
    Args:
        agent_type: Specific agent type to generate a prompt for (e.g., "MasterAgent", "SalesforceAgent")
        enabled_tools: List of enabled tool names, or None if all tools are enabled
        role: The role the agent should adopt (from AgentRole enum or string)
        examples: List of examples to include in the prompt
        context: Additional context information to include in the prompt
        include_date: Whether to include the current date and time in the prompt
        include_system_info: Whether to include system information in the prompt
        
    Returns:
        str: The customized system prompt
    """
    # Convert string role to enum if needed
    if isinstance(role, str):
        try:
            role = AgentRole(role.lower())
        except ValueError:
            logger.warning(f"Invalid role '{role}'. Using default.")
            role = AgentRole.ASSISTANT
    
    # Start with base template based on role or agent type
    if agent_type and agent_type in AGENT_TEMPLATES:
        base_prompt = AGENT_TEMPLATES[agent_type]
    elif role and role in ROLE_TEMPLATES:
        base_prompt = ROLE_TEMPLATES[role]
    else:
        # Default prompt
        base_prompt = "You are a helpful AI assistant that can use tools to help users accomplish tasks."
        
    # Combine user-provided context with system context
    full_context = {}
    
    # Add current date and time if requested
    if include_date:
        full_context["datetime"] = get_current_time_info()
        
    # Add system info if requested
    if include_system_info:
        full_context["system"] = get_system_info()
        
    # Add user-provided context, which may override system context
    if context:
        full_context.update(context)
        
    # Add the formatted context section
    if full_context:
        base_prompt += format_context_section(full_context)
    
    # Add examples if provided
    if examples:
        base_prompt += format_examples(examples)
    
    # Add tools section if provided
    if enabled_tools:
        base_prompt += format_tools_section(enabled_tools)
    
    # Add standard guidance
    base_prompt += "\n\nWhen using tools, explain what you are doing and why. Be direct and concise in your responses."
    
    return base_prompt 