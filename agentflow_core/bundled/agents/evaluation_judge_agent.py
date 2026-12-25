"""The private AgentFlow agent used to judge one evaluation candidate."""

from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.decorators import sub_agent
from agentflow_core.evals.judge_contract import (
    EVALUATION_JUDGE_AGENT_ID,
    EVALUATION_JUDGE_AGENT_NAME,
    EVALUATION_JUDGE_ROLE,
)
from agentflow_core.prompts.block_registry import static_block

static_block(
    "evaluation_judge_role",
    EVALUATION_JUDGE_ROLE,
    agents=[EVALUATION_JUDGE_AGENT_NAME],
    category="core",
    order=20,
    description="Evaluation judge role.",
)


@sub_agent(
    agent_id=EVALUATION_JUDGE_AGENT_ID,
    name=EVALUATION_JUDGE_AGENT_NAME,
    parents=[],
    description="Private tool-free agent that judges one evaluation candidate answer.",
    icon="check_circle",
    label="Evaluation Judge",
    llm_config={
        # No temperature: judges run with reasoning, where providers fix or reject it
        # (OpenAI reasoning models pin 1.0; Anthropic extended thinking rejects anything else).
        "max_tokens": 4096,
        "reasoning": {"mode": "effort", "effort": "low"},
    },
    verbosity="low",
)
class EvaluationJudgeAgent(SubAgent):
    """Judge a candidate answer without tools or delegated sub-agents."""

    configuration_cloneable = True
