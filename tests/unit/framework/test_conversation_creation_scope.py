"""Reject invalid persisted or serialized creation-scope contracts."""

from pydantic import ValidationError
import pytest

from agentflow_core.conversation_scope import ConversationCreationScope


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"path": [{"provider": "directory", "scope_type": "account", "scope_id": "account-a", "display_name": "   "}]},
        {"path": []},
        {"path": [{"provider": "directory", "scope_type": "account", "scope_id": " padded "}]},
        {"path": [{"provider": "directory", "scope_type": "account", "scope_id": 7}]},
        {"path": [{"provider": "directory", "scope_type": "account", "scope_id": "account-a", "token": "forbidden"}]},
    ],
)
def test_creation_scope_rejects_malformed_values(changes):
    with pytest.raises(ValidationError):
        ConversationCreationScope.model_validate(
            {
                "version": 1,
                "path": [{"provider": "directory", "scope_type": "account", "scope_id": "account-a"}],
                **changes,
            }
        )
