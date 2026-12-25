"""Execute Teams turns through the ordinary authenticated chat entry point."""

from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
from agentflow_core.channels.runtime import ChannelRuntimeRequest
from agentflow_core.execution.response_policy import observe_reply
from agentflow_core.teams.events import TeamsChannelMessage
from agentflow_core.utils.principal_ref import TEAMS_BOT_PROVIDER


async def run_teams_turn(
    *,
    tenant_id: str,
    principal_id: str,
    email: str | None,
    charged_principal_id: str,
    agent_id: str,
    conversation_id: str,
    message_id: str,
    message: TeamsChannelMessage,
) -> str:
    runtime = AgentFlowChannelRuntimeService(
        tenant_id=tenant_id,
        principal_user_id=principal_id,
        email=email,
        charged_principal_id=charged_principal_id,
        bot_provider=TEAMS_BOT_PROVIDER,
        budget_source_version="teams-channel-access/v1",
    )
    with observe_reply(conversation_id, addressed=message.mentions_bot) as decision:
        response = await runtime.run_turn(
            ChannelRuntimeRequest(
                agent_ref=agent_id,
                message=message.text,
                conversation_id=conversation_id,
                message_id=message_id,
                stream=False,
            )
        )
    if not isinstance(response, dict):
        raise RuntimeError("Teams chat returned an unsupported response")
    if response.get("run_status") != "completed" or response.get("error"):
        raise RuntimeError("The Teams agent turn did not complete. See the saved conversation for details.")
    if decision.declined:
        return ""
    text = response.get("assistant_message")
    if isinstance(text, str) and text:
        return text
    raise RuntimeError("The agent produced no visible text. Open the conversation in AgentFlow for its saved output.")
