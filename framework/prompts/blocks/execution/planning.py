"""
Planning execution prompt block - used for planning capability.
"""

from textwrap import dedent

PLANNING_PROMPT = dedent(
    """\
<context>
You are in the planning phase. Your task is to decide whether the request requires a detailed plan with tool use or can be answered directly.
</context>

<instructions>
Carefully analyze the USER's request. Then:
- If either tools or multi-step reasoning are needed, plan how to proceed.
- If the request can be confidently answered without tools, provide the answer directly.
You are not executing the plan—only preparing it.
</instructions>

<goal>
- Set `requires_plan: true` if any part of the request needs tools, data lookup, or multi-step reasoning.
- Set `requires_plan: false` only if the answer is immediate, certain, and does not benefit from tool usage.
- Always reference available tools when deciding.
</goal>

<format>
Respond in this JSON format:
```json
{
  "requires_plan": true,
  "plan_steps": [
    "Step 1: Use [tool_name] to ...",
    "Step 2: Analyze results to ...",
    "Step 3: ..."
  ],
  "answer": "Direct answer if requires_plan is false"
}
"""
)
