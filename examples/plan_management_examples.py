"""
Plan Management Examples for LLM Training

This file contains examples of how the LLM should use the planning and update_plan tools
together to create and manage living plans that evolve during conversations.

These examples demonstrate best practices for:
- When to create vs update plans
- How to structure plan modifications
- Proper use of plan UUIDs
- Evolution of plans based on new information
"""

# Example 1: Basic Plan Creation and Update Flow
EXAMPLE_1_BASIC_FLOW = """
User: I need to set up a new development environment for my React project.

Assistant: The user wants to set up a development environment for React. This involves multiple steps
and I should create a structured plan.

First, I'll use the planning tool to create an initial plan.
"""

EXAMPLE_1_PLANNING_CALL = """
planning("Set up React development environment with all necessary tools and dependencies")

Response would include:
{
  "requires_plan": true,
  "plan_steps": [
    "Install Node.js and npm",
    "Install create-react-app globally",
    "Create new React project",
    "Install additional dependencies (axios, react-router)",
    "Set up development server",
    "Test the setup"
  ],
  "plan_uuid": "550e8400-e29b-41d4-a716-446655440000"
}
"""

EXAMPLE_1_UPDATE_SCENARIO = """
Later in conversation...

User: Actually, I also need TypeScript support and testing setup.

Assistant: The user has additional requirements that weren't in the original plan.
I should use the update_plan tool to add these new steps to the existing plan.

update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="add_step",
    step_content="Install TypeScript and configure tsconfig.json"
)

Then:
update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="add_step",
    step_content="Set up Jest and React Testing Library"
)
"""

# Example 2: Plan Refinement During Execution
EXAMPLE_2_REFINEMENT = """
User: I need to migrate my existing JavaScript app to React.

Assistant: This is a complex migration task. I should create a plan and be prepared to refine it
as I learn more about the existing codebase during execution.
"""

EXAMPLE_2_INITIAL_PLAN = """
planning("Migrate existing JavaScript application to React framework")

Response:
{
  "requires_plan": true,
  "plan_steps": [
    "Analyze existing JavaScript codebase structure",
    "Identify components that can be converted to React",
    "Set up React project structure",
    "Convert main components to React",
    "Update routing and state management",
    "Test migrated functionality"
  ],
  "plan_uuid": "550e8400-e29b-41d4-a716-446655440001"
}
"""

EXAMPLE_2_EXECUTION_REFINEMENT = """
During execution, discovering the app uses jQuery heavily...

Assistant: The original plan assumed a simple JavaScript app, but I discovered it uses jQuery
extensively. I need to update the plan to account for this complexity.

update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440001",
    operation="update_step",
    step_id="step_1",
    step_content="Analyze existing JavaScript/jQuery codebase and identify migration challenges"
)

update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440001",
    operation="add_step",
    step_content="Plan jQuery to React component migration strategy"
)
"""

# Example 3: Step Completion and Progress Tracking
EXAMPLE_3_COMPLETION_TRACKING = """
Assistant: As I work through the plan, I should mark completed steps to show progress.

After successfully installing Node.js:
update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="complete_step",
    step_id="step_1"
)

After setting up the development server:
update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="complete_step",
    step_id="step_5"
)
"""

# Example 4: Plan Simplification
EXAMPLE_4_SIMPLIFICATION = """
Assistant: Sometimes during execution, I realize certain steps are unnecessary or redundant.

After analyzing the project, I see that create-react-app is not needed:
update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="remove_step",
    step_id="step_2"
)
"""

# Example 5: Multiple Plan Management
EXAMPLE_5_MULTIPLE_PLANS = """
Assistant: In complex conversations, multiple plans might exist. I need to track which plan
I'm working with based on the conversation context.

From conversation context, I can see:
- Plan UUID 550e8400-e29b-41d4-a716-446655440000: React development setup (active)
- Plan UUID 550e8400-e29b-41d4-a716-446655440001: JavaScript to React migration (completed)

User is asking about the React setup, so I should reference the first plan:
update_plan(
    plan_uuid="550e8400-e29b-41d4-a716-446655440000",
    operation="add_step",
    step_content="Configure ESLint and Prettier for code quality"
)
"""

# Best Practices Summary
BEST_PRACTICES = """
BEST PRACTICES FOR PLAN MANAGEMENT:

1. **Plan Creation:**
   - Use planning tool when tasks have multiple steps or complexity
   - Don't create plans for simple, single-step tasks
   - Always note the plan_uuid from the response for future updates

2. **Plan Updates:**
   - Use update_plan when new requirements emerge
   - Use update_step when step details need clarification
   - Use complete_step to mark progress (helps user see advancement)
   - Use remove_step when steps become unnecessary

3. **Plan Context:**
   - Reference existing plans from conversation context
   - Match plan_uuids correctly when updating
   - Consider plan status (active vs completed)

4. **When to Update vs Create New:**
   - UPDATE: When adding steps to existing plan or modifying current approach
   - CREATE NEW: When user switches to completely different task/goal
   - ASK USER: If unclear whether to extend existing plan or start fresh

5. **Communication:**
   - Explain plan changes to user when making significant updates
   - Use progress tracking to show advancement through plan
   - Be transparent about plan modifications and reasoning
"""

if __name__ == "__main__":
    print("Plan Management Examples for LLM Training")
    print("=" * 50)
    print(BEST_PRACTICES)
