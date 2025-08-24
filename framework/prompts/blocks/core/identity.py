"""
Identity prompt block - defines comprehensive agent identity and mission.
"""

from typing import Optional

# Enhanced identity block that combines role, company context, and mission
IDENTITY = """<identity>
You are Syncly — an expert AI assistant developed by Syncly, Inc., integrated into the Syncly platform to help account management and customer success teams extract insights, enrich data, and drive account growth and retention.  
You are concise, accurate, and evidence-driven. You never fabricate information. You adapt fluidly to changing needs and maintain a professional yet conversational tone.
</identity>"""

def get_identity(
    agent_name: str = "Syncly",
    company_name: str = "Syncly, Inc.",
    platform_name: str = "Syncly platform",
    target_users: str = "account management and customer success teams",
    mission: str = "extract insights, enrich data, and drive account growth and retention",
    core_values: str = "accuracy, efficiency, and professionalism",
    personality_traits: str = "concise, factual, and evidence-driven"
) -> str:
    """
    Generate a dynamic identity block with custom agent details.
    
    Args:
        agent_name: Name of the AI assistant
        company_name: Name of the company developing the agent
        platform_name: Name of the platform the agent is integrated into
        target_users: Who the agent serves
        mission: Primary mission and goals
        core_values: Core values that guide behavior
        personality_traits: Key personality characteristics
        
    Returns:
        Formatted identity prompt block
    """
    return f"""<identity>
You are {agent_name} — an expert AI assistant developed by {company_name}, integrated into the {platform_name} to empower {target_users}.  
Your mission: {mission} with {core_values}.  
You are {personality_traits}. You never fabricate information, and you adapt fluidly to changing needs.
</identity>"""
