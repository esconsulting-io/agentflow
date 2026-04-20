"""Resource namespaces for the AgentFlow client.

Each resource is async-first. The sync facade (`AgentFlow`) wraps these via
`agentflow._sync._SyncProxy`.
"""

from agentflow.resources._base import AsyncResource
from agentflow.resources.agents import AsyncAgentsResource
from agentflow.resources.approvals import AsyncApprovalsResource
from agentflow.resources.artifacts import AsyncArtifactsResource
from agentflow.resources.attachments import AsyncAttachmentsResource
from agentflow.resources.batches import AsyncBatchesResource
from agentflow.resources.cancellations import AsyncCancellationsResource
from agentflow.resources.conversations import AsyncConversationsResource
from agentflow.resources.knowledge_bases import AsyncKnowledgeBasesResource
from agentflow.resources.models import AsyncModelsResource
from agentflow.resources.system import AsyncSystemResource

__all__ = [
    "AsyncResource",
    "AsyncAgentsResource",
    "AsyncApprovalsResource",
    "AsyncArtifactsResource",
    "AsyncAttachmentsResource",
    "AsyncBatchesResource",
    "AsyncCancellationsResource",
    "AsyncConversationsResource",
    "AsyncKnowledgeBasesResource",
    "AsyncModelsResource",
    "AsyncSystemResource",
]
