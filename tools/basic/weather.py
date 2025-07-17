import os
import aiohttp
from datetime import datetime
from typing import Dict, Any, Optional

from pydantic import BaseModel

from framework import tool


class WeatherInput(BaseModel):
    location: str
    units: Optional[str] = "metric"


@tool(
    agent="MasterAgent",
    icon="weather", # <-- Add weather icon identifier
    tags=["weather", "location", "environment", "forecast", "temperature"],
    group="Weather & Environment",
)
async def get_weather(location: str, units: str = "metric") -> dict:
    """
    Get real-time weather data for a location using OpenWeatherMap API.

    Args:
        location: The location to get weather for (city name, "City,Country", etc.)
        units: Temperature units (metric, imperial, or standard)

    Returns:
        dict: Real weather information from OpenWeatherMap
    """
    # Get API key from environment
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        return {
            "error": "Configuration error",
            "message": "OPENWEATHER_API_KEY not found in environment variables. Please add your OpenWeatherMap API key to the .env file."
        }
    
    # OpenWeatherMap API endpoint
    url = "https://api.openweathermap.org/data/2.5/weather"
    
    params = {
        "q": location,
        "appid": api_key,
        "units": units
    }
    
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params) as response:
                if response.status == 200:
                    data = await response.json()
                    
                    # Extract and format the weather data
                    return {
                        "location": f"{data['name']}, {data['sys']['country']}",
                        "temperature": round(data["main"]["temp"], 1),
                        "feels_like": round(data["main"]["feels_like"], 1),
                        "units": units,
                        "condition": data["weather"][0]["description"].title(),
                        "humidity": data["main"]["humidity"],
                        "pressure": data["main"]["pressure"],
                        "wind_speed": round(data["wind"]["speed"], 1),
                        "wind_direction": data["wind"].get("deg", 0),
                        "cloudiness": data["clouds"]["all"],
                        "visibility": round(data.get("visibility", 0) / 1000, 1),  # Convert to km
                        "timestamp": datetime.now().isoformat(),
                        "sunrise": datetime.fromtimestamp(data["sys"]["sunrise"]).strftime("%H:%M"),
                        "sunset": datetime.fromtimestamp(data["sys"]["sunset"]).strftime("%H:%M"),
                        "source": "OpenWeatherMap"
                    }
                elif response.status == 404:
                    return {
                        "error": "Location not found",
                        "message": f"Location '{location}' not found. Please check the location name and try again. You can use formats like 'London', 'Paris,FR', or 'New York,US'."
                    }
                elif response.status == 401:
                    return {
                        "error": "Authentication error",
                        "message": "Invalid API key. Please check your OPENWEATHER_API_KEY in the .env file."
                    }
                else:
                    return {
                        "error": f"API request failed",
                        "message": f"OpenWeatherMap API returned status {response.status}. Please try again later."
                    }
                    
    except aiohttp.ClientError as e:
        return {
            "error": "Network error",
            "message": f"Failed to connect to OpenWeatherMap service: {str(e)}"
        }
    except Exception as e:
        return {
            "error": "Unexpected error",
            "message": f"An error occurred while fetching weather data: {str(e)}"
        }
