"""Bundled selection probes use the persisted fixture dispatcher without live tool egress."""

import pytest

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.evals.dispatcher import EvalEnvironmentDispatchError, dispatch_eval_environment_tool
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_bundled_selection_environment_matches_typed_probes_and_refuses_other_calls(processing_tenant):
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("selection-probe"), title="Tool selection fixture"
    )

    async def dispatch(name, arguments):
        return await dispatch_eval_environment_tool(
            eval_environment="tool_selection", conversation_id=conversation.id, tool_name=name, arguments=arguments
        )

    assert await dispatch("calculator", {"number1": 7, "number2": 3, "operator": "^"}) == "Result: 343"
    stats = await dispatch(
        "python_stats", {"dataset": "cr_0123456789ab", "columns": ["revenue"], "include_correlations": False}
    )
    assert stats["result"]["descriptive_stats"]["revenue"]["mean"] == 25
    grouped = await dispatch(
        "execute_code",
        {
            "dataset": "cr_0123456789ab",
            "language": "python",
            "code": "result = df.groupby('region')['revenue'].sum().to_dict()",
        },
    )
    assert grouped["result"] == [{"region": "East", "revenue": 30}, {"region": "West", "revenue": 70}]
    for tool_name, arguments in [
        ("calculator", {"number1": 3, "number2": 7, "operator": "^"}),
        ("send_email", {"body": "Never send this"}),
    ]:
        with pytest.raises(EvalEnvironmentDispatchError):
            await dispatch(tool_name, arguments)
