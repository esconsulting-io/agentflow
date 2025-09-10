"""
Location Detection Tool

Detects user location using multiple methods:
1. IP-based geolocation (automatic, no permissions needed)
2. Browser geolocation (high accuracy, requires user permission - future enhancement)
3. Session storage (user-set preferred location - future enhancement)
"""

import httpx
import asyncio
from typing import Optional, Dict, Any, AsyncGenerator, Literal

from framework import tool
from framework.models.agent_models import LocationResult
from framework.logging.enhanced_logger import get_logger
from config.settings import MASTER_AGENT_NAME

logger = get_logger()


@tool(
    agent=MASTER_AGENT_NAME,
    icon="map_pin",
    icon_color="green",
    tags=["location", "geolocation", "utility"],
    group="Basic Utilities",
    description="Detect user's location using IP geolocation or browser data"
)
async def get_user_location(
    method: Literal["auto", "ip", "manual"] = "auto",
    latitude: Optional[float] = None,  # For manual location setting
    longitude: Optional[float] = None,  # For manual location setting
    **kwargs  # Framework-injected context
) -> LocationResult:
    """
    Detect user's current location using various methods.
    
    This tool can determine the user's location through:
    - IP geolocation (automatic, works everywhere)
    - Manual coordinates (when lat/lon provided)
    - Future: Browser geolocation API for high accuracy
    - Future: Session-stored user preferences
    
    Args:
        method (str): Detection method - "auto", "ip", "manual"
        latitude (float, optional): Manual latitude for precise location
        longitude (float, optional): Manual longitude for precise location
        **kwargs: Framework-injected context parameters
        
    Returns:
        LocationResult: Structured location data with coordinates, address, and metadata
        
    Raises:
        Exception: If location detection fails
    """
    
    logger.info(f"Starting location detection with method: {method}")
    
    try:
        # Handle manual location input
        if method == "manual" or (latitude is not None and longitude is not None):
            if latitude is None or longitude is None:
                raise ValueError("Both latitude and longitude required for manual location")
                
            logger.info(f"Using manual location: {latitude}, {longitude}")
            
            # Reverse geocode the coordinates to get address info
            location_data = await _reverse_geocode(latitude, longitude)
            
            result = LocationResult(
                latitude=latitude,
                longitude=longitude,
                city=location_data.get("city"),
                region=location_data.get("region"),
                country=location_data.get("country"),
                country_code=location_data.get("country_code"),
                timezone=location_data.get("timezone"),
                accuracy_meters=1.0,  # Manual input is precise
                detection_method="manual",
                formatted_address=location_data.get("formatted_address"),
                map_url=f"https://www.openstreetmap.org/?mlat={latitude}&mlon={longitude}&zoom=12"
            )
            
            yield result
            return
        
        # Default to IP geolocation for "auto" or "ip" methods
        logger.info("Using IP geolocation for location detection")
        
        # Get location from IP address
        location_data = await _get_ip_location()
        
        result = LocationResult(
            latitude=location_data["latitude"],
            longitude=location_data["longitude"],
            city=location_data.get("city"),
            region=location_data.get("region"),
            country=location_data.get("country"),
            country_code=location_data.get("country_code"),
            timezone=location_data.get("timezone"),
            accuracy_meters=location_data.get("accuracy_meters", 10000.0),  # IP location is approximate
            detection_method="ip_geolocation",
            formatted_address=location_data.get("formatted_address"),
            map_url=f"https://www.openstreetmap.org/?mlat={location_data['latitude']}&mlon={location_data['longitude']}&zoom=10"
        )
        
        logger.info(f"Location detected: {result.city}, {result.country} ({result.latitude}, {result.longitude})")
        yield result
        
    except Exception as e:
        logger.error(f"Location detection failed: {e}")
        
        # Fallback to a default location (e.g., San Francisco)
        fallback_lat, fallback_lon = 37.7749, -122.4194
        logger.warning(f"Using fallback location: San Francisco")
        
        result = LocationResult(
            latitude=fallback_lat,
            longitude=fallback_lon,
            city="San Francisco",
            region="California",
            country="United States",
            country_code="US",
            timezone="America/Los_Angeles",
            accuracy_meters=50000.0,  # Very low accuracy for fallback
            detection_method="fallback",
            formatted_address="San Francisco, CA, USA",
            map_url=f"https://www.openstreetmap.org/?mlat={fallback_lat}&mlon={fallback_lon}&zoom=10"
        )
        
        yield result


async def _get_ip_location() -> Dict[str, Any]:
    """Get location from IP address using a free geolocation service."""
    try:
        # Using ipapi.co - free tier allows 1000 requests/day
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get("https://ipapi.co/json/")
            response.raise_for_status()
            data = response.json()
            
            # Handle potential API errors
            if "error" in data:
                raise Exception(f"IP geolocation API error: {data['error']}")
            
            return {
                "latitude": float(data.get("latitude", 0)),
                "longitude": float(data.get("longitude", 0)),
                "city": data.get("city"),
                "region": data.get("region"),
                "country": data.get("country_name"),
                "country_code": data.get("country_code"),
                "timezone": data.get("timezone"),
                "accuracy_meters": 10000.0,  # IP geolocation is city-level accurate
                "formatted_address": f"{data.get('city', '')}, {data.get('region', '')}, {data.get('country_name', '')}"
            }
            
    except Exception as e:
        logger.warning(f"Primary IP geolocation failed: {e}, trying backup service")
        
        # Backup service: ip-api.com
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get("http://ip-api.com/json/")
                response.raise_for_status()
                data = response.json()
                
                if data.get("status") != "success":
                    raise Exception(f"Backup IP geolocation failed: {data.get('message', 'Unknown error')}")
                
                return {
                    "latitude": float(data.get("lat", 0)),
                    "longitude": float(data.get("lon", 0)),
                    "city": data.get("city"),
                    "region": data.get("regionName"),
                    "country": data.get("country"),
                    "country_code": data.get("countryCode"),
                    "timezone": data.get("timezone"),
                    "accuracy_meters": 10000.0,
                    "formatted_address": f"{data.get('city', '')}, {data.get('regionName', '')}, {data.get('country', '')}"
                }
                
        except Exception as backup_error:
            logger.error(f"Backup IP geolocation also failed: {backup_error}")
            raise Exception("All IP geolocation services failed")


async def _reverse_geocode(latitude: float, longitude: float) -> Dict[str, Any]:
    """Convert coordinates to address information using reverse geocoding."""
    try:
        # Using OpenStreetMap Nominatim API (free, no API key required)
        async with httpx.AsyncClient(timeout=10.0) as client:
            url = f"https://nominatim.openstreetmap.org/reverse"
            params = {
                "lat": latitude,
                "lon": longitude,
                "format": "json",
                "addressdetails": 1
            }
            headers = {
                "User-Agent": "AgentFlow/1.0 (Location Detection Tool)"
            }
            
            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
            
            address = data.get("address", {})
            
            return {
                "city": address.get("city") or address.get("town") or address.get("village"),
                "region": address.get("state") or address.get("province"),
                "country": address.get("country"),
                "country_code": address.get("country_code", "").upper(),
                "timezone": None,  # Nominatim doesn't provide timezone
                "formatted_address": data.get("display_name", f"{latitude}, {longitude}")
            }
            
    except Exception as e:
        logger.warning(f"Reverse geocoding failed: {e}")
        return {
            "city": None,
            "region": None,
            "country": None,
            "country_code": None,
            "timezone": None,
            "formatted_address": f"{latitude}, {longitude}"
        } 