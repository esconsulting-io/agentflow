from typing import Union
from pydantic import BaseModel
from tools import mcp

class CalculatorInput(BaseModel):
    operation: str
    a: Union[int, float]
    b: Union[int, float]


@mcp.tool()
def calculator(operation: str, a: Union[int, float], b: Union[int, float]) -> dict:
    """
    Perform basic arithmetic operations.
    
    Args:
        operation: The arithmetic operation to perform
        a: First number
        b: Second number
        
    Returns:
        dict: Result of the calculation
    """
    operations = {
        "add": lambda a, b: a + b,
        "subtract": lambda a, b: a - b,
        "multiply": lambda a, b: a * b,
        "divide": lambda a, b: a / b if b != 0 else "Error: Division by zero"
    }
    
    if operation not in operations:
        return {"error": f"Unsupported operation: {operation}"}
    
    result = operations[operation](a, b)
    return {"result": result} 