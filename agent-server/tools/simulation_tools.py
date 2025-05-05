import asyncio
from typing import Any
import logging  # Import logging
import random
import time

# from tools import mcp, tool # Remove this import
# Import the master agent instance from main
# This creates a slight coupling, but is necessary for the decorator to work
# A more decoupled approach might use a central registry or pass the agent differently.
# from main import master_agent # Old import
# Remove direct import of master_agent
# from core import master_agent  # Import from new central config
from framework import tool  # Import the new tool decorator

# Setup logger
logger = logging.getLogger(__name__)

# Predefined test data
TEST_USERS = {
    "user_1": {
        "name": "Alice Smith",
        "email": "alice@test.com",
        "location": "New York",
    },
    "user_2": {
        "name": "Bob Jones",
        "email": "bob@test.com",
        "location": "San Francisco",
    },
    "user_3": {
        "name": "Charlie Brown",
        "email": "charlie@test.com",
        "location": "Chicago",
    },
}


# Register with the master agent
@tool(
    agent="MasterAgent",  # Use string reference instead of direct object
    description="Simulates an API call with specified success rate and potential delay.",
    tags=["simulation", "testing", "api"],
)
async def fetch_user_data(user_id: str, delay: float = 0.0) -> dict[str, Any]:
    """
    A test tool that simulates fetching user data from a database.
    Returns predefined data for specific user IDs.

    Args:
        user_id (str): The ID of the user to fetch (must be one of: user_1, user_2, user_3).
        delay (float): Optional delay in seconds to simulate processing time.

    Returns:
        dict: User data including name, email, and location.
    """
    if delay > 0:
        await asyncio.sleep(delay)

    if user_id not in TEST_USERS:
        raise ValueError(
            f"Unknown user ID: {user_id}. Must be one of: {', '.join(TEST_USERS.keys())}"
        )

    return {"user_id": user_id, "data": TEST_USERS[user_id]}


# Register with the master agent
@tool(agent="MasterAgent", tags=["test", "math", "calculation"], group="Testing")
async def test_math(operation: str, value: float, delay: float = 0.0) -> dict[str, Any]:
    """
    A test tool that performs simple math operations with predictable results.
    Useful for testing parallel and serial execution.

    Args:
        operation (str): The operation to perform ('double', 'triple', 'add_10').
        value (float): The input value.
        delay (float): Optional delay in seconds to simulate processing time.

    Returns:
        dict: Result of the operation.
    """
    if delay > 0:
        await asyncio.sleep(delay)

    result = value
    if operation == "double":
        result = value * 2
    elif operation == "triple":
        result = value * 3
    elif operation == "add_10":
        result = value + 10
    else:
        raise ValueError(f"Unknown operation: {operation}")

    return {"input": value, "operation": operation, "result": result}
