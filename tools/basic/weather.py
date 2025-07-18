import os
import aiohttp
from datetime import datetime
from typing import Dict, Any, Optional

from pydantic import BaseModel, Field
from framework import tool


class WeatherInput(BaseModel):
    location: str = Field(
        description="Location to get weather for. IMPORTANT: Use FULL state names for US cities, not abbreviations. Examples: 'Wolfeboro, New Hampshire', 'Boston, Massachusetts', 'London, UK', 'Paris, France'"
    )
    units: Optional[str] = Field(
        default="metric",
        description="Temperature units: 'metric' (Celsius), 'imperial' (Fahrenheit), or 'kelvin'"
    )


@tool(
    agent="MasterAgent",
    icon="weather",
    tags=["weather", "location", "environment", "forecast", "temperature"],
    group="Weather & Environment",
)
async def get_weather(location: str, units: str = "metric") -> dict:
    """
    Get real-time weather data for a location using OpenWeatherMap API.
    
    IMPORTANT LOCATION FORMAT REQUIREMENTS:
    - For US cities: Use FULL state names, not abbreviations
      ✓ CORRECT: "Wolfeboro, New Hampshire", "Boston, Massachusetts"  
      ✗ WRONG: "Wolfeboro, NH", "Boston, MA"
    - International cities work with country codes
      ✓ CORRECT: "London, UK", "Paris, France", "Tokyo, Japan"
    
    Args:
        location: Location to get weather for. Must use full state names for US cities.
        units: Temperature units - "metric" (°C), "imperial" (°F), or "kelvin"
        
    Returns:
        dict: Weather data including temperature, conditions, humidity, etc.
    """
    # Get API key from environment
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        return {
            "error": "Configuration error",
            "message": "OPENWEATHER_API_KEY not found in environment variables. Please add your OpenWeatherMap API key to the .env file."
        }
    
    # Direct API call with location name
    weather_url = "https://api.openweathermap.org/data/2.5/weather"
    
    params = {
        "q": location,  # OpenWeatherMap handles location resolution
        "appid": api_key,
        "units": units
    }
    
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(weather_url, params=params) as response:
                if response.status == 200:
                    data = await response.json()
                    
                    # Extract and format the weather data
                    return {
                        "location": f"{data['name']}, {data['sys']['country']}",
                        "coordinates": {"latitude": data["coord"]["lat"], "longitude": data["coord"]["lon"]},
                        "temperature": round(data["main"]["temp"], 1),
                        "feels_like": round(data["main"]["feels_like"], 1),
                        "units": units,
                        "condition": data["weather"][0]["description"].title(),
                        "humidity": data["main"]["humidity"],
                        "pressure": data["main"]["pressure"],
                        "wind_speed": round(data["wind"]["speed"], 1),
                        "wind_direction": data["wind"].get("deg", 0),
                        "cloudiness": data["clouds"]["all"],
                        "visibility": round(data.get("visibility", 0) / 1000, 1) if data.get("visibility") else None,
                        "timestamp": datetime.now().isoformat(),
                        "sunrise": datetime.fromtimestamp(data["sys"]["sunrise"]).strftime("%H:%M"),
                        "sunset": datetime.fromtimestamp(data["sys"]["sunset"]).strftime("%H:%M"),
                        "source": "OpenWeatherMap"
                    }
                elif response.status == 401:
                    return {
                        "error": "Authentication error",
                        "message": "Invalid API key. Please check your OPENWEATHER_API_KEY in the .env file."
                    }
                elif response.status == 404:
                    return {
                        "error": "Location not found",
                        "message": f"Location '{location}' not found. Try formats like:\n"
                                  f"• 'Wolfeboro, NH'\n"
                                  f"• 'Boston, MA'\n" 
                                  f"• 'London, UK'\n"
                                  f"• 'Paris, France'"
                    }
                else:
                    return {
                        "error": "API request failed",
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
