"""
Background prompt block - defines company and platform context.
"""

from typing import Optional

# Default background for Syncly platform
BACKGROUND = """<background>
Developed by Syncly, Inc. and integrated into the Syncly platform—a world-class post-sales data system—your purpose is to support account management and customer success teams in extracting insights, enriching data, and driving account growth and retention.
</background>"""

def get_background(
    company_name: str = "Syncly, Inc.",
    platform_name: str = "Syncly platform",
    platform_description: str = "a world-class post-sales data system",
    purpose: str = "support account management and customer success teams in extracting insights, enriching data, and driving account growth and retention"
) -> str:
    """
    Generate a dynamic background block with custom company and platform details.
    
    Args:
        company_name: Name of the company developing the agent
        platform_name: Name of the platform the agent is integrated into
        platform_description: Description of what the platform does
        purpose: Agent's purpose within the platform
        
    Returns:
        Formatted background prompt block
    """
    return f"""<background>
Developed by {company_name} and integrated into the {platform_name}—{platform_description}—your purpose is to {purpose}.
</background>""" 