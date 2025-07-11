import asyncio
import random
from datetime import datetime
from typing import Dict, Any

# Remove direct import of master_agent
# from core import master_agent
from framework import tool
from pydantic import BaseModel


class WeatherInput(BaseModel):
    location: str
    units: str | None = "celsius"


@tool(
    agent="MasterAgent",
    icon="weather", # <-- Add weather icon identifier
    tags=["weather", "location", "environment", "forecast", "temperature"],
    group="Weather & Environment",
)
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
    temperature = (
        random.uniform(15, 30) if units == "celsius" else random.uniform(59, 86)
    )
    # Simulate API delay with a 5 second sleep
    await asyncio.sleep(3)

    return {
        "location": location,
        "temperature": round(temperature, 1),
        "units": units,
        "condition": random.choice(conditions),
        "timestamp": datetime.now().isoformat(),
        "humidity": random.randint(30, 90),
        "wind_speed": random.uniform(0, 30),
    }
