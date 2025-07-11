# agent-server/tools/calculator.py
import asyncio
import json
import logging
import math
from typing import Dict, Any, Union, Optional, List

from config.error_handling import ToolError
from framework.decorators import tool
from pydantic import BaseModel, Field

# Setup logger for this module
logger = logging.getLogger(__name__)

# --- Configuration (Agent to register these tools to) ---
# You can make this configurable if needed, e.g., via environment variables or a config file.
# For now, let's assume they are for the MasterAgent or a general "CalculatorAgent".
TARGET_AGENT_FOR_CALCULATOR_TOOLS = "MasterAgent" 

# --- Calculator Tool Functions ---

# Note: For simple arithmetic, Pydantic schema generation from type hints might be sufficient.
# If more complex validation is needed, define Pydantic input models.

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_add",
    description="Adds two numbers (a + b) and returns the result.",
    tags=["math", "arithmetic", "calculation", "sum", "addition"],
    group="Calculator",
)
async def add_numbers(a: float, b: float) -> Dict[str, Any]:
    """
    Adds two numbers and returns the result.

    Args:
        a: The first number.
        b: The second number.

    Returns:
        A dictionary containing the operation name and the result.
    """
    result = a + b
    logger.info(f"Calculator: Adding {a} and {b} to get {result}")
    return {"operation": "addition", "a": a, "b": b, "result": result}

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_subtract",
    description="Subtracts the second number from the first (a - b) and returns the result.",
    tags=["math", "arithmetic", "calculation", "difference", "subtraction"],
    group="Calculator",
)
async def subtract_numbers(a: float, b: float) -> Dict[str, Any]:
    """
    Subtracts the second number from the first and returns the result.

    Args:
        a: The first number (minuend).
        b: The second number (subtrahend).

    Returns:
        A dictionary containing the operation name and the result.
    """
    result = a - b
    logger.info(f"Calculator: Subtracting {b} from {a} to get {result}")
    return {"operation": "subtraction", "a": a, "b": b, "result": result}

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_multiply",
    description="Multiplies two numbers (a * b) and returns the result.",
    tags=["math", "arithmetic", "calculation", "product", "multiplication"],
    group="Calculator",
)
async def multiply_numbers(a: float, b: float) -> Dict[str, Any]:
    """
    Multiplies two numbers and returns the result.

    Args:
        a: The first number.
        b: The second number.

    Returns:
        A dictionary containing the operation name and the result.
    """
    result = a * b
    logger.info(f"Calculator: Multiplying {a} and {b} to get {result}")
    return {"operation": "multiplication", "a": a, "b": b, "result": result}

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_divide",
    description="Divides the first number by the second (a / b) and returns the result. Handles division by zero.",
    tags=["math", "arithmetic", "calculation", "quotient", "division"],
    group="Calculator",
)
async def divide_numbers(a: float, b: float) -> Dict[str, Any]:
    """
    Divides the first number by the second and returns the result.

    Args:
        a: The numerator.
        b: The denominator.

    Returns:
        A dictionary containing the operation name and the result, or an error for division by zero.
    """
    if b == 0:
        logger.error("Calculator: Attempt to divide by zero.")
        # Raise your framework's specific ToolError
        raise ToolError(
            message="Division by zero is undefined.",
            tool_name="calculator_divide", # Use the specific tool name
            error_type="EXECUTION_ERROR", # Or VALIDATION_ERROR if preferred for this case
            inputs={"a": a, "b": b},
            is_retryable=False # Division by zero is not typically retryable
        )
    result = a / b
    logger.info(f"Calculator: Dividing {a} by {b} to get {result}")
    return {"operation": "division", "a": a, "b": b, "result": result}

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_exponentiate",
    description="Raises the first number (base) to the power of the second number (exponent) (a^b).",
    tags=["math", "arithmetic", "power", "exponent"],
    group="Calculator",
)
async def exponentiate_number(base: float, exponent: float) -> Dict[str, Any]:
    """
    Raises the base to the power of the exponent.

    Args:
        base: The base number.
        exponent: The exponent.

    Returns:
        A dictionary containing the operation and result.
    """
    try:
        # math.pow can be blocking for very large numbers, though unlikely for typical LLM use.
        # For true async or CPU-bound, asyncio.to_thread would be robust. Here, direct call is likely fine.
        result = await asyncio.to_thread(math.pow, base, exponent)
        logger.info(f"Calculator: Raising {base} to the power of {exponent} to get {result}")
        return {"operation": "exponentiation", "base": base, "exponent": exponent, "result": result}
    except ValueError as e: # math.pow can raise ValueError for certain inputs (e.g., negative base to fractional power)
        logger.error(f"Calculator: Error during exponentiation for base={base}, exponent={exponent}: {e}")
        raise ToolError(
            message=f"Exponentiation error: {e}",
            tool_name="calculator_exponentiate",
            error_type="EXECUTION_ERROR",
            inputs={"base": base, "exponent": exponent}
        )

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_factorial",
    description="Calculates the factorial of a non-negative integer (n!).",
    tags=["math", "arithmetic", "factorial"],
    group="Calculator",
)
async def calculate_factorial(n: int) -> Dict[str, Any]:
    """
    Calculates the factorial of a non-negative integer.

    Args:
        n: The non-negative integer.

    Returns:
        A dictionary containing the operation and result.
    """
    if not isinstance(n, int) or n < 0:
        logger.error(f"Calculator: Factorial called with invalid input: {n}")
        raise ToolError(
            message="Factorial is only defined for non-negative integers.",
            tool_name="calculator_factorial",
            error_type="VALIDATION_ERROR",
            inputs={"n": n}
        )
    try:
        # math.factorial can be CPU-bound for large n
        result = await asyncio.to_thread(math.factorial, n)
        logger.info(f"Calculator: Calculating factorial of {n} to get {result}")
        return {"operation": "factorial", "n": n, "result": result}
    except ValueError as e: # Should be caught by initial check, but defensive
         logger.error(f"Calculator: Error during factorial for n={n}: {e}")
         raise ToolError(message=str(e), tool_name="calculator_factorial", error_type="EXECUTION_ERROR", inputs={"n":n})


@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_is_prime",
    description="Checks if a given integer is a prime number.",
    tags=["math", "number theory", "prime"],
    group="Calculator",
)
async def check_if_prime(n: int) -> Dict[str, Any]:
    """
    Checks if a number is prime.

    Args:
        n: The integer to check.

    Returns:
        A dictionary containing the number, operation, and boolean result.
    """
    if not isinstance(n, int):
        raise ToolError("Input for prime check must be an integer.", tool_name="calculator_is_prime", error_type="VALIDATION_ERROR", inputs={"n":n})

    is_p = False
    if n <= 1:
        is_p = False
    elif n <= 3:
        is_p = True
    elif n % 2 == 0 or n % 3 == 0:
        is_p = False
    else:
        i = 5
        is_p = True # Assume prime until proven otherwise
        while i * i <= n:
            if n % i == 0 or n % (i + 2) == 0:
                is_p = False
                break
            i += 6
    
    logger.info(f"Calculator: Checking if {n} is prime. Result: {is_p}")
    return {"operation": "prime_check", "number": n, "result": is_p}

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator_square_root",
    description="Calculates the square root of a non-negative number.",
    tags=["math", "arithmetic", "square root"],
    group="Calculator",
)
async def calculate_square_root(n: float) -> Dict[str, Any]:
    """
    Calculates the square root of a non-negative number.

    Args:
        n: The number to calculate the square root of.

    Returns:
        A dictionary containing the operation and result.
    """
    if n < 0:
        logger.error("Calculator: Attempt to calculate square root of a negative number.")
        raise ToolError(
            message="Square root of a negative number is undefined in real numbers.",
            tool_name="calculator_square_root",
            error_type="VALIDATION_ERROR",
            inputs={"n": n}
        )
    try:
        result = await asyncio.to_thread(math.sqrt, n)
        logger.info(f"Calculator: Calculating square root of {n} to get {result}")
        return {"operation": "square_root", "number": n, "result": result}
    except ValueError as e: # Should be caught by initial check
         logger.error(f"Calculator: Error during square_root for n={n}: {e}")
         raise ToolError(message=str(e), tool_name="calculator_square_root", error_type="EXECUTION_ERROR", inputs={"n":n})

@tool(
    agent=TARGET_AGENT_FOR_CALCULATOR_TOOLS,
    name="calculator",
    description="Perform basic mathematical calculations including addition, subtraction, multiplication, division, and percentage calculations",
    tags=["math", "basic", "calculation"],
    group="basic"
)
def calculator(
    operation: str,
    numbers: List[Union[int, float]],
    precision: Optional[int] = 2
) -> Union[int, float]:
    """
    Perform basic mathematical operations.
    
    Args:
        operation: The operation to perform. Supported: "add", "subtract", "multiply", "divide", "percentage"
        numbers: List of numbers to operate on
        precision: Number of decimal places for the result (default: 2)
    
    Returns:
        The result of the mathematical operation
    
    Examples:
        >>> calculator("add", [1, 2, 3])
        6
        >>> calculator("multiply", [4, 5])
        20
        >>> calculator("divide", [10, 2])
        5.0
        >>> calculator("percentage", [50, 200])
        25.0
    """
    if not numbers:
        raise ValueError("At least one number is required")
    
    if operation == "add":
        result = sum(numbers)
    elif operation == "subtract":
        result = numbers[0]
        for num in numbers[1:]:
            result -= num
    elif operation == "multiply":
        result = 1
        for num in numbers:
            result *= num
    elif operation == "divide":
        if len(numbers) < 2:
            raise ValueError("Division requires at least 2 numbers")
        result = numbers[0]
        for num in numbers[1:]:
            if num == 0:
                raise ValueError("Cannot divide by zero")
            result /= num
    elif operation == "percentage":
        if len(numbers) != 2:
            raise ValueError("Percentage calculation requires exactly 2 numbers")
        result = (numbers[0] / numbers[1]) * 100
    else:
        raise ValueError(f"Unsupported operation: {operation}")
    
    # Round to specified precision if it's a float
    if isinstance(result, float):
        result = round(result, precision)
        # Return as int if it's a whole number
        if result == int(result):
            result = int(result)
    
    return result

# --- Remove your old CalculatorInput, _sync_calculator, and calculator async wrapper ---
# class OperationType(str, Enum): ...
# class CalculatorInput(BaseModel): ...
# def _sync_calculator(...): ...
# @tool(...) async def calculator(operation: str, a: int | float, b: int | float) -> dict: ...