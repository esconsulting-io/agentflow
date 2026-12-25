"""Filter the model reply before streaming and persistence."""

from agentflow_core.agents._models import ChatTurnPayload
from agentflow_core.models.response_policy import ReplyDecision

_NO_REPLY = "<no_reply/>"
OPTIONAL_REPLY_INSTRUCTION = (
    "Answer requests meant for you and contribute when useful. "
    "If the user asks you not to reply, people are talking to each other, or you have nothing useful to add, "
    f"do not call tools and output exactly {_NO_REPLY}."
)


class ReplyStream:
    """Strip reserved markup before checkpoints and streaming, retaining incomplete prefixes."""

    def __init__(self, decision: ReplyDecision) -> None:
        self.decision = decision
        self.pending = ""

    def feed(self, text: str) -> str:
        text = (self.pending + text).replace(_NO_REPLY, "")
        self.pending = ""
        for size in range(min(len(text), len(_NO_REPLY) - 1), 0, -1):
            if text.endswith(_NO_REPLY[:size]):
                self.pending = text[-size:]
                return text[:-size]
        return text

    def finish(self, payload: ChatTurnPayload, visible: str) -> str:
        self.decision.declined = (
            payload.final_response == _NO_REPLY
            and not visible
            and not payload.tool_calls
            and not payload.generation_feedback
            and not payload.artifact_publications
            and not payload.streamed_artifact_ids
            and payload.finish_reason in (None, "stop")
        )
        if not payload.final_response and self.pending:
            return visible + self.pending
        return payload.final_response.replace(_NO_REPLY, "")
