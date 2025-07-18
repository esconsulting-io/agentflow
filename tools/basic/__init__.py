"""
Basic Tools Package

This package contains fundamental tools like calculator, weather, and text processing.
"""

# Import the tool functions to trigger their @tool decorators
from .calculator import *
from .weather import get_current_weather, get_weather_forecast
from .text_to_structured_data import convert_text_to_structured_data

__all__ = [
    # Calculator tools
    'add_numbers',
    'subtract_numbers', 
    'multiply_numbers',
    'divide_numbers',
    'exponentiate_number',
    'calculate_factorial',
    'check_if_prime',
    'calculate_square_root',
    'calculator',
    # Weather tools
    'get_current_weather',
    'get_weather_forecast',
    # Text processing tools
    'convert_text_to_structured_data'
]
