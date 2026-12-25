"""Reserved-key contract for the conversation-part seq carried on message dicts.

A pure data-shape concern with no dependency on history rebuild I/O, kept in a
neutral leaf module so memory/compaction and tool-execution consumers can read
and strip the seq without importing the heavyweight rebuilder.
"""

from typing import Any

from agentflow_core.model_requests.message_metadata import HISTORY_BOOKKEEPING_KEYS, SEQ_KEY


def message_seq(message: dict[str, Any]) -> int | None:
    """Read the source conversation-part seq stamped on a message dict."""
    seq = message.get(SEQ_KEY)
    return seq if isinstance(seq, int) else None


def without_input_seq(history: list[dict[str, Any]], seq: int) -> list[dict[str, Any]]:
    """The current persisted turn is sent as agent input, once, outside the rebuilt history."""
    return [message for message in history if message_seq(message) != seq]


def strip_seq_keys(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of ``messages`` with reserved seq and citation provenance removed.

    Called at every LLM boundary so the internal seq bookkeeping never reaches
    a provider request. Messages without the key are passed through by identity
    (no copy) so the common no-seq path stays allocation-free.
    """
    private = HISTORY_BOOKKEEPING_KEYS
    return [
        {key: value for key, value in message.items() if key not in private}
        if private.intersection(message)
        else message
        for message in messages
    ]
