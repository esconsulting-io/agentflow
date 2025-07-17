import os
import aiohttp
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple

from pydantic import BaseModel

from framework import tool


class WeatherInput(BaseModel):
    location: str
    units: Optional[str] = "metric"


async def _geocode_location(location: str, api_key: str) -> Optional[Tuple[float, float, str]]:
    """
    Use OpenWeatherMap's Geocoding API to resolve location to coordinates.
    Returns (lat, lon, resolved_name) or None if not found.
    """
    # Try multiple location format variations
    location_variations = [
        location,  # Original format
        location.replace(",", ", "),  # Add spaces after commas
        location.strip(),  # Remove extra whitespace
    ]
    
    # If it looks like "City, State" format, try "City, State, US"
    if "," in location and len(location.split(",")) == 2:
        parts = [part.strip() for part in location.split(",")]
        if len(parts[1]) == 2:  # State abbreviation
            location_variations.append(f"{parts[0]}, {parts[1]}, US")
    
    geocoding_url = "http://api.openweathermap.org/geo/1.0/direct"
    
    for variation in location_variations:
        try:
            params = {
                "q": variation,
                "limit": 5,
                "appid": api_key
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.get(geocoding_url, params=params) as response:
                    if response.status == 200:
                        data = await response.json()
                        if data:
                            # Return the first (most relevant) result
                            result = data[0]
                            lat = result["lat"]
                            lon = result["lon"]
                            
                            # Build a cleaner location name
                            name = result["name"]
                            if "state" in result and result["state"]:
                                name = f"{name}, {result['state']}"
                            if "country" in result:
                                name = f"{name}, {result['country']}"
                            
                            return lat, lon, name
        except Exception:
            # Continue to next variation if this one fails
            continue
    
    return None


@tool(
    agent="MasterAgent",
    icon="weather",
    tags=["weather", "location", "environment", "forecast", "temperature"],
    group="Weather & Environment",
)
async def get_weather(location: str, units: str = "metric") -> dict:
    """
    Get real-time weather data for a location using OpenWeatherMap API with enhanced location resolution.

    This tool first uses geocoding to accurately resolve location names, making it more effective 
    for small towns, cities with ambiguous names, and various location formats.

    Args:
        location: The location to get weather for. Supports multiple formats:
                 - City name: "London", "Paris", "Wolfeboro"  
                 - City, State: "Boston, MA", "Wolfeboro, NH"
                 - City, Country: "London, UK", "Paris, France"
                 - City, State, Country: "New York, NY, US"
                 - Full addresses work too: "123 Main St, Boston, MA"
        units: Temperature units (metric, imperial, or standard)

    Returns:
        dict: Real weather information from OpenWeatherMap with enhanced location accuracy
    """
    # Get API key from environment
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        return {
            "error": "Configuration error",
            "message": "OPENWEATHER_API_KEY not found in environment variables. Please add your OpenWeatherMap API key to the .env file."
        }
    
    # Step 1: Geocode the location to get coordinates
    geocoding_result = await _geocode_location(location, api_key)
    
    if not geocoding_result:
        return {
            "error": "Location not found",
            "message": f"Location '{location}' could not be found. Please try:\n"
                      f"• Full city name: 'Wolfeboro' or 'Wolfeboro, New Hampshire'\n"
                      f"• City with state: 'Boston, MA' or 'Manchester, NH'\n" 
                      f"• City with country: 'London, UK' or 'Paris, France'\n"
                      f"• Check spelling and try variations of the location name"
        }
    
    lat, lon, resolved_location_name = geocoding_result
    
    # Step 2: Get weather data using coordinates (most accurate method)
    weather_url = "https://api.openweathermap.org/data/2.5/weather"
    
    params = {
        "lat": lat,
        "lon": lon,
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
                        "location": resolved_location_name,  # Use our resolved name
                        "coordinates": {"latitude": lat, "longitude": lon},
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
