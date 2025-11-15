from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.prompts import create_system_prompt

logger = get_logger()

# --- TasksAgent Specific Configuration ---

# Custom instructions focusing on task management
TASKS_CUSTOM_INSTRUCTIONS = """When managing tasks:
- Call list_tasks without parameters to get all tasks, or with completed=false for outstanding tasks only.
- Answer task questions directly rather than asking for more information.
- Present results concisely with task name, status, due date, and assignees.
- When creating tasks, the name is required; other fields are optional.
"""


# NOTE: Agent configuration now comes from database
# This class is registered via AgentFactory in agents/__init__.py
# Database agent type: 'tasks'
# Parent agent: MainAgent (via agent_relationships table)
class TasksAgent(SubAgent):
    """
    Specialized agent for task operations.

    This agent provides comprehensive task management capabilities including:
    - Creating and managing tasks
    - Listing and searching tasks
    - Updating task status and details
    - Task assignment and tracking
    - Due date management

    Uses the modular prompt system with tasks-specific blocks, focusing
    on task data operations and management.
    """

    @property
    def system_prompt(self) -> str:
        """Get the agent system prompt using the modular system."""
        # Build a minimal, focused prompt: role + instructions only
        return create_system_prompt(
            tool_manager=self.tool_manager,
            selected_blocks=["role", "instructions"],
            examples=None,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context,
            custom_blocks={
                "role": (
                    "You are an expert task manager. Your goal is to quickly "
                    "manage and track tasks by creating, updating, and organizing "
                    "task data. Prefer answering directly; only ask a "
                    "clarifying question when a required parameter is missing."
                )
            },
            include_date=True,
            include_tools=True,
        )

