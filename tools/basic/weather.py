import os
import asyncio
import aiohttp
import ssl
from datetime import datetime
from typing import Dict, Any, Optional, Literal

from pydantic import BaseModel, Field
from framework import tool
from framework.models.core_models import RetryStrategy, RetryConfig


class WeatherInput(BaseModel):
    location: str = Field(
        description="Location to get weather for. IMPORTANT: Use FULL state names for US cities, not abbreviations. Examples: 'Wolfeboro, New Hampshire', 'Boston, Massachusetts', 'London, UK', 'Paris, France'"
    )
    units: Optional[str] = Field(
        default="metric",
        description="Temperature units: 'metric' (Celsius), 'imperial' (Fahrenheit), or 'kelvin'. Use 'imperial' for US cities to get Fahrenheit."
    )


@tool(
    agent="MasterAgent",
    icon="cloud",
    icon_color="blue",
    tags=["weather", "current", "temperature", "conditions"],
    group="Weather & Environment",
    retry_config=RetryConfig(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
        delay=1.0,
        backoff_factor=2.0,
        max_retry_time=30.0
    )
)
async def get_current_weather(
    location: str,
    units: Literal["metric", "imperial", "kelvin"] = "imperial"
) -> dict:
    """
    Get current weather conditions for a location using OpenWeatherMap API.

    Args:
        location: The location to get current weather for (city, state, country). Use FULL names for U.S. cities and states, not abbreviations.
        units: Temperature units ('metric' for Celsius, 'imperial' for Fahrenheit - recommended for US locations, 'kelvin')

    Returns:
        dict: Current weather information including temperature, conditions, humidity, etc.
    """
    
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        return {
            "error": "OpenWeatherMap API key not found. Please set OPENWEATHER_API_KEY environment variable."
        }
    
    # Current weather endpoint
    weather_url = "https://api.openweathermap.org/data/2.5/weather"
    
    params = {
        "q": location,
        "appid": api_key,
        "units": units
    }
    
    # Configure headers and timeout to prevent connection issues
    headers = {
        "User-Agent": "AgentFlow-Weather-Tool/1.0 (https://github.com/agentflow/agentflow)"
    }
    
    # Create SSL context and connector for better reliability
    ssl_context = ssl.create_default_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context, limit=10, limit_per_host=2)
    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    
    async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=connector) as session:
        async with session.get(weather_url, params=params) as response:
            if response.status == 404:
                return {
                    "error": f"Location '{location}' not found. Try using full state names for US cities (e.g., 'Boston, Massachusetts' instead of 'Boston, MA')"
                }
            elif response.status == 401:
                return {
                    "error": "Invalid API key. Please check your OPENWEATHER_API_KEY environment variable."
                }
            elif response.status != 200:
                error_text = await response.text()
                return {
                    "error": f"Weather API error: {response.status} - {error_text}"
                }
            
            data = await response.json()
            
            # Format the response
            return {
                "location": f"{data['name']}, {data['sys']['country']}",
                "current_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "temperature": {
                    "current": data['main']['temp'],
                    "feels_like": data['main']['feels_like'],
                    "min": data['main']['temp_min'],
                    "max": data['main']['temp_max'],
                    "units": "°C" if units == "metric" else "°F" if units == "imperial" else "K"
                },
                "conditions": {
                    "main": data['weather'][0]['main'],
                    "description": data['weather'][0]['description']
                },
                "humidity": f"{data['main']['humidity']}%",
                "pressure": f"{data['main']['pressure']} hPa",
                "visibility": f"{data.get('visibility', 'N/A')} meters",
                "wind": {
                    "speed": data['wind'].get('speed', 0),
                    "direction": data['wind'].get('deg', 0)
                }
            }


@tool(
    agent="MasterAgent", 
    icon="cloud",
    tags=["weather", "forecast", "future", "temperature"],
    group="Weather & Environment",
    retry_config=RetryConfig(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
        delay=1.0,
        backoff_factor=2.0,
        max_retry_time=30.0
    )
)
async def get_weather_forecast(
    location: str,
    units: Literal["metric", "imperial", "kelvin"] = "metric"
) -> dict:
    """
    Get 5-day weather forecast with 3-hour intervals for a location using OpenWeatherMap API.

    Args:
        location: The location to get forecast for (city, state, country). Use FULL names for U.S. cities and states, not abbreviations.
        units: Temperature units ('metric' for Celsius, 'imperial' for Fahrenheit - recommended for US locations, 'kelvin')

    Returns:
        dict: 5-day forecast with 3-hour intervals, includes daily summaries
    """
    
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        return {
            "error": "OpenWeatherMap API key not found. Please set OPENWEATHER_API_KEY environment variable."
        }
    
    # 5-day forecast endpoint
    forecast_url = "https://api.openweathermap.org/data/2.5/forecast"
    
    params = {
        "q": location,
        "appid": api_key,
        "units": units
    }
    
    # Configure headers and timeout to prevent connection issues
    headers = {
        "User-Agent": "AgentFlow-Weather-Tool/1.0 (https://github.com/agentflow/agentflow)"
    }
    
    # Create SSL context and connector for better reliability
    ssl_context = ssl.create_default_context()
    connector = aiohttp.TCPConnector(ssl=ssl_context, limit=10, limit_per_host=2)
    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    
    async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=connector) as session:
        async with session.get(forecast_url, params=params) as response:
            if response.status == 404:
                return {
                    "error": f"Location '{location}' not found. Try using full state names for US cities (e.g., 'Boston, Massachusetts' instead of 'Boston, MA')"
                }
            elif response.status == 401:
                return {
                    "error": "Invalid API key. Please check your OPENWEATHER_API_KEY environment variable."
                }
            elif response.status != 200:
                error_text = await response.text()
                return {
                    "error": f"Weather API error: {response.status} - {error_text}"
                }
            
            data = await response.json()
            
            # Process forecast data
            forecasts = []
            daily_summaries = {}
            
            units_symbol = "°C" if units == "metric" else "°F" if units == "imperial" else "K"
            
            for item in data['list']:
                dt = datetime.fromtimestamp(item['dt'])
                date_key = dt.strftime("%Y-%m-%d")
                
                forecast_item = {
                    "datetime": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "temperature": {
                        "temp": item['main']['temp'],
                        "feels_like": item['main']['feels_like'],
                        "temp_min": item['main']['temp_min'],
                        "temp_max": item['main']['temp_max'],
                        "units": units_symbol
                    },
                    "conditions": {
                        "main": item['weather'][0]['main'],
                        "description": item['weather'][0]['description']
                    },
                    "humidity": f"{item['main']['humidity']}%",
                    "precipitation_probability": f"{item.get('pop', 0) * 100:.0f}%",
                    "wind": {
                        "speed": item['wind'].get('speed', 0),
                        "direction": item['wind'].get('deg', 0)
                    }
                }
                
                forecasts.append(forecast_item)
                
                # Build daily summary
                if date_key not in daily_summaries:
                    daily_summaries[date_key] = {
                        "date": date_key,
                        "temp_min": item['main']['temp_min'],
                        "temp_max": item['main']['temp_max'],
                        "conditions": [],
                        "avg_humidity": 0,
                        "max_precipitation": 0,
                        "count": 0
                    }
                
                daily = daily_summaries[date_key]
                daily["temp_min"] = min(daily["temp_min"], item['main']['temp_min'])
                daily["temp_max"] = max(daily["temp_max"], item['main']['temp_max'])
                daily["conditions"].append(item['weather'][0]['main'])
                daily["avg_humidity"] += item['main']['humidity']
                daily["max_precipitation"] = max(daily["max_precipitation"], item.get('pop', 0) * 100)
                daily["count"] += 1
            
            # Finalize daily summaries
            for daily in daily_summaries.values():
                daily["avg_humidity"] = round(daily["avg_humidity"] / daily["count"])
                daily["most_common_condition"] = max(set(daily["conditions"]), key=daily["conditions"].count)
                del daily["conditions"], daily["count"]
            
            return {
                "location": f"{data['city']['name']}, {data['city']['country']}",
                "forecast_period": "5 days, 3-hour intervals",
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "daily_summaries": list(daily_summaries.values()),
                "detailed_forecast": forecasts[:20]  # Limit to first 20 entries (2.5 days) for readability
            }
