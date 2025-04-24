def get_system_prompt(enabled_tools=None):
    """
    Get the system prompt for the agent.
    
    Args:
        enabled_tools: List of enabled tool names, or None if all tools are enabled
        
    Returns:
        str: The system prompt
    """
    base_prompt = """You are a helpful AI assistant that can use tools to help users accomplish tasks.
You should be direct, concise, and efficient in your responses.
When using tools, explain what you are doing and why."""

    if enabled_tools:
        tools_section = "\n\nYou have access to the following tools:\n"
        for tool in enabled_tools:
            tools_section += f"- {tool}\n"
        return base_prompt + tools_section
    
    return base_prompt 