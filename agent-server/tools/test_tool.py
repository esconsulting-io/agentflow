import asyncio
from typing import Dict, Any
from tools import mcp, tool

# Predefined test data
TEST_USERS = {
    "user_1": {
        "name": "Alice Smith",
        "email": "alice@test.com",
        "location": "New York"
    },
    "user_2": {
        "name": "Bob Jones",
        "email": "bob@test.com",
        "location": "San Francisco"
    },
    "user_3": {
        "name": "Charlie Brown",
        "email": "charlie@test.com",
        "location": "Chicago"
    }
}

@tool(tags=["test", "user", "data"], group="Testing")
async def fetch_user_data(user_id: str, delay: float = 0.0) -> Dict[str, Any]:
    """
    A test tool that simulates fetching user data from a database.
    Returns predefined data for specific user IDs.
    
    Args:
        user_id: The ID of the user to fetch (must be one of: user_1, user_2, user_3)
        delay: Optional delay in seconds to simulate processing time
        
    Returns:
        dict: User data including name, email, and location
    """
    if delay > 0:
        await asyncio.sleep(delay)
        
    if user_id not in TEST_USERS:
        raise ValueError(f"Unknown user ID: {user_id}. Must be one of: {', '.join(TEST_USERS.keys())}")
        
    return {
        "user_id": user_id,
        "data": TEST_USERS[user_id]
    }

@tool(tags=["test", "math", "calculation"], group="Testing")
async def test_math(operation: str, value: float, delay: float = 0.0) -> Dict[str, Any]:
    """
    A test tool that performs simple math operations with predictable results.
    Useful for testing parallel and serial execution.
    
    Args:
        operation: The operation to perform ('double', 'triple', 'add_10')
        value: The input value
        delay: Optional delay in seconds to simulate processing time
        
    Returns:
        dict: Result of the operation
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
        
    return {
        "input": value,
        "operation": operation,
        "result": result
    } 