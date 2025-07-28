"""
Examples context block - provides examples for the agent to follow.
"""

from typing import List, Dict, Any

def get_examples_context(examples: List[Dict[str, Any]]) -> str:
    """
    Generate an examples context block with formatted examples.
    
    Args:
        examples: List of example dictionaries
        
    Returns:
        Formatted examples context block
    """
    if not examples:
        return ""

    examples_text = "\n<examples>\n"
    for i, example in enumerate(examples):
        examples_text += f"Example {i+1}:\n"

        # Format input
        examples_text += "Input: "
        if "input" in example:
            input_params = example["input"]
            if isinstance(input_params, dict):
                examples_text += ", ".join(
                    [f"{k}={v}" for k, v in input_params.items()]
                )
            else:
                examples_text += str(input_params)
        elif "query" in example:
            examples_text += example["query"]
        else:
            examples_text += str(example)

        # Format output
        examples_text += "\nOutput: "
        if "output" in example:
            output_value = example["output"]
            examples_text += str(output_value)
        elif "response" in example:
            examples_text += example["response"]
        examples_text += "\n\n"

    examples_text += "</examples>"
    return examples_text 