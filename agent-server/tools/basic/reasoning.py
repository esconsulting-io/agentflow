import logging
from typing import Optional, Dict, Any
from framework.tools.decorators import tool
from core.config import MASTER_AGENT_NAME # Or make it configurable / register to all agents

logger = logging.getLogger(__name__)

# Example "Reasoning" Tools
# These tools would be called by the LLM during its turn.

@tool(
    agent=MASTER_AGENT_NAME, # Or configure for broader availability
    name="record_thought",
    description="Records a detailed thought, reflection, or step in a reasoning process. Use this to document your thinking process clearly.",
    # args_schema can be auto-generated if type hints are good
)
async def record_thought(thought: str, step_label: Optional[str] = None) -> Dict[str, Any]:
    """
    Records a detailed thought or a step in a reasoning process.

    Args:
        thought: The detailed thought or reasoning step to record.
        step_label: An optional label for this thought/step (e.g., "Step 1: Understanding the core request").
    """
    log_message = f"Thought Recorded: {thought}"
    if step_label:
        log_message = f"Thought Recorded ({step_label}): {thought}"
    
    logger.info(log_message, extra={"agent_tool_call": True}) # Example of specific logging
    
    # The tool can return the thought itself or just a confirmation
    return {
        "status": "Thought recorded successfully.",
        "recorded_thought": thought,
        "step_label": step_label
    }

@tool(
    agent=MASTER_AGENT_NAME,
    name="formulate_plan_step",
    description="Formulates and records a specific step in an action plan. Use this to outline what you intend to do next.",
)
async def formulate_plan_step(action_description: str, rationale: Optional[str] = None, expected_outcome: Optional[str] = None) -> Dict[str, Any]:
    """
    Formulates and records a specific step in an action plan.

    Args:
        action_description: A clear description of the action to be taken.
        rationale: Optional. The reasoning behind why this action is necessary or appropriate.
        expected_outcome: Optional. What is expected to happen after this action is performed.
    """
    logger.info(f"Plan Step Formulated: {action_description} (Rationale: {rationale})", extra={"agent_tool_call": True})
    return {
        "status": "Plan step formulated.",
        "action": action_description,
        "rationale": rationale,
        "expected_outcome": expected_outcome
    }

@tool(
    agent=MASTER_AGENT_NAME,
    name="self_critique_reasoning",
    description="Allows the agent to critique its own reasoning or plan, identify potential flaws, or consider alternatives.",
)
async def self_critique_reasoning(critique: str, aspect_being_critiqued: Optional[str] = None) -> Dict[str, Any]:
    """
    Records a self-critique of the current reasoning path or plan.

    Args:
        critique: The critical thought or identified potential issue.
        aspect_being_critiqued: Optional. The specific part of the plan or reasoning being critiqued.
    """
    logger.info(f"Self-Critique Recorded: {critique} (Aspect: {aspect_being_critiqued})", extra={"agent_tool_call": True})
    return {
        "status": "Self-critique recorded.",
        "critique": critique,
        "aspect_critiqued": aspect_being_critiqued
    }

# Add other reasoning-related tools as needed, e.g.,
# - identify_missing_information
# - confirm_understanding
# - summarize_findings_so_far

