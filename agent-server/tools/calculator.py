from typing import Union
from enum import Enum
from pydantic import BaseModel, validator
from tools import tool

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
    a: Union[int, float]
    b: Union[int, float]

    @validator('operation')
    def normalize_operation(cls, v):
        operation_aliases = {
            "addition": "add",
            "subtraction": "subtract",
            "multiplication": "multiply",
            "division": "divide"
        }
        return operation_aliases.get(v, v)

@tool(tags=["math", "arithmetic", "calculation", "compute", "numbers"], group="Calculator")
def calculator(operation: str, a: Union[int, float], b: Union[int, float]) -> dict:
    """
    Perform basic arithmetic operations.
    
    Args:
        operation: The arithmetic operation to perform (add/addition, subtract/subtraction, multiply/multiplication, divide/division)
        a: First number
        b: Second number
        
    Returns:
        dict: Result of the calculation
    """
    # Normalize operation names
    operation_aliases = {
        "addition": "add",
        "subtraction": "subtract",
        "multiplication": "multiply",
        "division": "divide"
    }
    
    # Convert operation alias to standard name if needed
    operation = operation_aliases.get(operation, operation)
    
    operations = {
        "add": lambda a, b: a + b,
        "subtract": lambda a, b: a - b,
        "multiply": lambda a, b: a * b,
        "divide": lambda a, b: a / b if b != 0 else "Error: Division by zero"
    }
    
    if operation not in operations:
        valid_ops = list(operations.keys()) + list(operation_aliases.keys())
        return {"error": f"Unsupported operation: {operation}. Valid operations are: {', '.join(valid_ops)}"}
    
    result = operations[operation](a, b)
    return {"result": result} 