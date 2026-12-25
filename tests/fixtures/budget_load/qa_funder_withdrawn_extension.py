"""The qa-funder extension after a release that no longer contributes its budget funder."""

from agentflow_core.extensions import AgentFlowExtension
from agentflow_core.plugins.registry import register_runtime_auth_provider
from tests.fixtures.budget_load.qa_funder_extension import PROVIDER_ID, QaRuntimeAuthProvider


def register() -> None:
    register_runtime_auth_provider(PROVIDER_ID, QaRuntimeAuthProvider())


extension = AgentFlowExtension(id="qa-funder", version="1.1.0", register=register)
