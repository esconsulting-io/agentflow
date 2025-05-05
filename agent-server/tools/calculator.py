import asyncio  # Need asyncio for to_thread
import logging  # Import logging
from enum import Enum

from error_handling import ToolError
from framework import tool
from pydantic import BaseModel, field_validator

# Setup logger for this module
logger = logging.getLogger(__name__)


class OperationType(str, Enum):
    ADD = "add"
    SUBTRACT = "subtract"
    MULTIPLY = "multiply"
    DIVIDE = "divide"
    ADDITION = "addition"
    SUBTRACTION = "subtraction"
    MULTIPLICATION = "multiplication"
    DIVISION = "division"


class CalculatorInput(BaseModel):
    operation: OperationType
    a: int | float
    b: int | float

    @field_validator("operation", mode="before")
    def normalize_operation(cls, v):
        if isinstance(v, OperationType):
            return v
        if isinstance(v, str):
            operation_aliases = {
                "addition": "add",
                "subtraction": "subtract",
                "multiplication": "multiply",
                "division": "divide",
            }
            normalized = operation_aliases.get(v.lower(), v.lower())
            return normalized
        raise ValueError("Invalid type for operation")


# --- Synchronous Core Logic ---
def _sync_calculator(operation: str, a: int | float, b: int | float) -> dict:
    """Core synchronous logic for calculator."""
    # Normalize operation names
    operation_aliases = {
        "addition": "add",
        "subtraction": "subtract",
        "multiplication": "multiply",
        "division": "divide",
    }
    operation = operation_aliases.get(operation, operation)

    operations = {
        "add": lambda x, y: x + y,
        "subtract": lambda x, y: x - y,
        "multiply": lambda x, y: x * y,
        "divide": lambda x, y: x / y if y != 0 else None,
    }

    if operation not in operations:
        valid_ops = list(operations.keys()) + list(operation_aliases.keys())
        raise ToolError(
            f"Unsupported operation: {operation}. Valid: {', '.join(valid_ops)}",
            tool_name="calculator",
            error_type="VALIDATION",
            inputs={"operation": operation, "a": a, "b": b},
            is_retryable=False,
        )

    func = operations[operation]
    result = func(a, b)

    if result is None:
        raise ToolError(
            "Division by zero.",
            tool_name="calculator",
            error_type="EXECUTION",
            inputs={"operation": operation, "a": a, "b": b},
            is_retryable=False,
        )

    return {"result": result}


# --- Async Wrapper for Framework ---
@tool(
    # Access master_agent from core only when the decorator is executed
    agent="MasterAgent",  # Use string instead of direct object reference
    tags=["math", "arithmetic", "calculation", "compute", "numbers"],
    group="Calculator",
)
async def calculator(operation: str, a: int | float, b: int | float) -> dict:
    """
    Perform basic arithmetic operations (async wrapper).

    Args:
        operation: The arithmetic operation to perform (add/addition, subtract/subtraction, multiply/multiplication, divide/division)
        a: First number
        b: Second number

    Returns:
        dict: Result of the calculation or error message.
    """
    # Run the synchronous logic in a separate thread
    try:
        return await asyncio.to_thread(_sync_calculator, operation=operation, a=a, b=b)
    except Exception as e:
        # Catch errors from the sync function (like ToolError) and re-raise
        # Or potentially wrap in a new ToolError if needed
        logger.error(
            f"Error during calculator execution via to_thread: {e}", exc_info=True
        )
        if isinstance(e, ToolError):
            raise e  # Re-raise ToolError as is
        else:
            # Wrap unexpected errors
            raise ToolError(
                f"Unexpected error in calculator: {str(e)}",
                tool_name="calculator",
                error_type="UNEXPECTED_EXECUTION",
                inputs={"operation": operation, "a": a, "b": b},
            )
