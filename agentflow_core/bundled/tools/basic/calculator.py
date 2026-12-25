"""Simple calculator tool for basic math operations."""

import math
import operator as operator_module
from typing import Annotated, Literal

from agentflow_core.decorators import tool
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tool_arguments import AppliesWhen

# Setup logger for this module
logger = get_logger(__name__)

_BINARY_OPS = {
    "+": (operator_module.add, "Calculator: Adding {number1} and {number2} to get {result}"),
    "-": (operator_module.sub, "Calculator: Subtracting {number2} from {number1} to get {result}"),
    "*": (operator_module.mul, "Calculator: Multiplying {number1} and {number2} to get {result}"),
    "/": (operator_module.truediv, "Calculator: Dividing {number1} by {number2} to get {result}"),
    "^": (operator_module.pow, "Calculator: Raising {number1} to the power of {number2} to get {result}"),
}


@tool(
    side_effects="none",
    parallel_safe=True,
    name="calculator",
    label="Calculator",
    description=(
        "Compute one arithmetic step exactly: number1 <operator> number2 for +, -, *, / or ^ (power), or the square "
        "root of number1 for sqrt. Returns 'Result: <value>'. For multi-step formulas, statistics or data, use "
        "python_analysis or python_stats instead. Errors (VALIDATION_ERROR): division by zero, square root of a "
        "negative number."
    ),
    tags=["math", "arithmetic", "calculation"],
    group="Calculator",
    icon="calculator",
)
async def calculator(
    number1: float,
    number2: Annotated[float | None, AppliesWhen("operator", ("+", "-", "*", "/", "^"), required=True)] = None,
    *,
    operator: Literal["+", "-", "*", "/", "^", "sqrt"],
) -> str:
    """Performs basic calculations with two numbers.

    Args:
        number1: First operand, or the value whose square root sqrt takes, e.g. 12.5.
        number2: Second operand, e.g. 4.
        operator: One of the exact symbols +, -, *, /, ^ (power) or sqrt; words such as "plus" are rejected.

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
    elif operator in _BINARY_OPS:
        assert number2 is not None  # AppliesWhen rejects a missing number2 at the tool boundary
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
