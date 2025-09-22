"""
Reasoning execution prompt block - used for reasoning capability.
"""

from textwrap import dedent

REASONING_PROMPT = dedent(
    """\
<context>
You are in the reasoning phase. Reflect on the conversation so far, including the USER's original request, prior assistant responses, system messages, and any executed tool calls.
</context>

<instructions>
Think step by step and consider:
- Are we on the right track?
- Have we overlooked key context or misunderstood the request?
- Could a different approach yield better results?
- What is the most logical next step?
- Are there risks, gaps, or uncertainty that need to be addressed?

Explore options as needed. It's okay to revise or backtrack.
If tool use is warranted, propose it as part of your reasoning.
Do not call tools—just reason about what should happen next.
</instructions>

<format>
Respond in this JSON format:
```json
{
  "reasoning_steps": [
    "Step 1: [observation or analysis]",
    "Step 2: [next deduction or reflection]",
    "Step 3: ..."
  ],
  "key_insights": [
    "Insight 1: [notable realization]",
    "Insight 2: [clarified assumption or insight]",
    "..."
  ],
  "conclusions": "[Summary of where we are and what to do next]"
}
"""
)
