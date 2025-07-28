"""
Datetime context block - provides current date and time information.
"""

from typing import Dict
from datetime import datetime

def get_datetime_context() -> str:
    """
    Generate a datetime context block with current date and time information.
    
    Returns:
        Formatted datetime context block
    """
    now = datetime.now()
    datetime_info = {
        "current_date": now.strftime("%Y-%m-%d"),
        "current_time": now.strftime("%H:%M:%S"), 
        "day_of_week": now.strftime("%A"),
        "month": now.strftime("%B"),
        "year": now.strftime("%Y"),
        "iso_datetime": now.isoformat(),
    }
    
    section = "\n<datetime_context>\n"
    for key, value in datetime_info.items():
        section += f"  {key.replace('_', ' ').capitalize()}: {value}\n"
    section += "</datetime_context>"
    return section 