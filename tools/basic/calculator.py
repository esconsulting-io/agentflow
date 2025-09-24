"""Simple calculator tool for basic math operations."""

import logging
import math
from typing import Literal

from config.settings import MASTER_AGENT_NAME
from framework.decorators import tool

# Setup logger for this module
logger = logging.getLogger(__name__)


@tool(
    agent=MASTER_AGENT_NAME,
    name="calculator",
    description="Performs basic calculations with two numbers using standard mathematical operators",
    tags=["math", "arithmetic", "calculation"],
    group="Calculator",
    icon="calculator",
    require_approval=True,
)
async def calculator(
    number1: float, number2: float, operator: Literal["+", "-", "*", "/", "^", "sqrt"]
) -> str:
    """Performs basic calculations with two numbers.

    Args:
        number1: First number in the calculation
        number2: Second number in the calculation (ignored for sqrt operation)
        operator: Operation symbol to perform (+, -, *, /, ^, sqrt)
               Note: Only these exact symbols are supported, not words

    Returns:
        Result of the calculation as a formatted string
    """
    try:
        if operator == "+":
            result = number1 + number2
            logger.info(f"Calculator: Adding {number1} and {number2} to get {result}")
        elif operator == "-":
            result = number1 - number2
            logger.info(
                f"Calculator: Subtracting {number2} from {number1} to get {result}"
            )
        elif operator == "*":
            result = number1 * number2
            logger.info(
                f"Calculator: Multiplying {number1} and {number2} to get {result}"
            )
        elif operator == "/":
            if number2 == 0:
                logger.error("Calculator: Attempt to divide by zero")
                return "Error: Division by zero"
            result = number1 / number2
            logger.info(f"Calculator: Dividing {number1} by {number2} to get {result}")
        elif operator == "^":
            result = number1**number2
            logger.info(
                f"Calculator: Raising {number1} to the power of {number2} to get {result}"
            )
        elif operator == "sqrt":
            if number1 < 0:
                logger.error(
                    "Calculator: Attempt to calculate square root of negative number"
                )
                return "Error: Cannot take square root of negative number"
            result = math.sqrt(number1)
            logger.info(
                f"Calculator: Calculating square root of {number1} to get {result}"
            )
        else:
            logger.error(f"Calculator: Unsupported operator '{operator}'")
            return f"Error: Unsupported operator '{operator}'"

        # Format the result
        if isinstance(result, float) and result.is_integer():
            result = int(result)

        return f"Result: {result}"
    except Exception as e:
        logger.error(f"Calculator: Unexpected error during calculation: {e}")
        return f"Error: {str(e)}"
