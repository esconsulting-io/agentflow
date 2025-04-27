from typing import Optional
from pydantic import BaseModel
import random
from datetime import datetime
# Import the actual master_agent instance
from core import master_agent
from framework import tool

class WeatherInput(BaseModel):
    location: str
    units: Optional[str] = "celsius"

@tool(agent=master_agent, tags=["weather", "location", "environment", "forecast", "temperature"], group="Weather & Environment")
async def get_weather(location: str, units: str = "celsius") -> dict:
    """
    Get mock weather data for a location.
    
    Args:
        location: The location to get weather for
        units: Temperature units (celsius or fahrenheit)
        
    Returns:
        dict: Weather information
    """
    # Mock weather data
    conditions = ["sunny", "cloudy", "rainy", "snowy", "partly cloudy"]
    temperature = random.uniform(15, 30) if units == "celsius" else random.uniform(59, 86)
    
    return {
        "location": location,
        "temperature": round(temperature, 1),
        "units": units,
        "condition": random.choice(conditions),
        "timestamp": datetime.now().isoformat(),
        "humidity": random.randint(30, 90),
        "wind_speed": random.uniform(0, 30)
    } 