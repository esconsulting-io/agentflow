"""Execute Teams turns through the ordinary authenticated chat entry point."""

from app.endpoints.execution import BaseAgentRequest, chat_with_agent
from framework.extensions.budget_context import resolve_budget_context
from framework.identity.principal import AuthenticatedPrincipal, parse_canonical_principal_id
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.teams.events import TeamsChannelMessage


async def run_teams_turn(
    *,
    tenant_id: str,
    principal_id: str,
    email: str,
    agent_id: str,
    conversation_id: str,
    message_id: str,
    message: TeamsChannelMessage,
) -> str:
    identity = parse_canonical_principal_id(principal_id)
    principal = AuthenticatedPrincipal(
        identity=identity, credential_identity=identity, email=email, tenant_name=tenant_id
    )
    budget = await resolve_budget_context(
        principal=to_plugin_auth_principal(principal), tenant_name=tenant_id, scope_path=None
    )
    principal = principal.model_copy(update={"runtime_budget_context": budget})
    response = await chat_with_agent(
        request=BaseAgentRequest(
            message=message.text, conversation_id=conversation_id, message_id=message_id, stream=False, verbose=True
        ),
        id=agent_id,
        current_user=principal,
        credentials=None,
    )
    if not isinstance(response, dict):
        raise RuntimeError("Teams chat returned an unsupported response")
    if response.get("run_status") != "completed" or response.get("error"):
        raise RuntimeError("The Teams agent turn did not complete. See the saved conversation for details.")
    text = response.get("assistant_message")
    if isinstance(text, str) and text:
        return text
    raise RuntimeError("The agent produced no visible text. Open the conversation in AgentFlow for its saved output.")
