"""Simple calculator tool for basic math operations."""

import logging
import math
import operator as operator_module
from typing import Literal

from framework.decorators import tool
from framework.exceptions import ToolError

# Setup logger for this module
logger = logging.getLogger(__name__)

_BINARY_OPS = {
    "+": (operator_module.add, "Calculator: Adding {number1} and {number2} to get {result}"),
    "-": (operator_module.sub, "Calculator: Subtracting {number2} from {number1} to get {result}"),
    "*": (operator_module.mul, "Calculator: Multiplying {number1} and {number2} to get {result}"),
    "/": (operator_module.truediv, "Calculator: Dividing {number1} by {number2} to get {result}"),
    "^": (operator_module.pow, "Calculator: Raising {number1} to the power of {number2} to get {result}"),
}


@tool(
    agent=["MainAgent"],
    name="calculator",
    label="Calculator",
    description="Performs basic calculations with two numbers using standard mathematical operators",
    tags=["math", "arithmetic", "calculation"],
    group="Calculator",
    icon="calculator",
)
async def calculator(
    number1: float,
    number2: float | None = None,
    *,
    operator: Literal["+", "-", "*", "/", "^", "sqrt"],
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
    if operator == "sqrt":
        if number1 < 0:
            raise ToolError(
                "Cannot take square root of negative number",
                tool_name="calculator",
                error_type="VALIDATION_ERROR",
                is_retryable=False,
            )
        result = math.sqrt(number1)
        logger.info(f"Calculator: Calculating square root of {number1} to get {result}")
    elif number2 is None:
        raise ToolError(
            "number2 is required for +, -, *, /, and ^ operations",
            tool_name="calculator",
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    elif operator in _BINARY_OPS:
        if operator == "/" and number2 == 0:
            raise ToolError(
                "Division by zero",
                tool_name="calculator",
                error_type="VALIDATION_ERROR",
                is_retryable=False,
            )
        operation, log_template = _BINARY_OPS[operator]
        result = operation(number1, number2)
        logger.info(log_template.format(number1=number1, number2=number2, result=result))
    else:
        raise ToolError(
            f"Unsupported operator: {operator!r}. Use one of: +, -, *, /, ^, sqrt",
            tool_name="calculator",
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )

    # Format the result
    if isinstance(result, float) and result.is_integer():
        result = int(result)

    return f"Result: {result}"
