"""Reserved-key contract for the conversation-part seq carried on message dicts.

A pure data-shape concern with no dependency on history rebuild I/O, kept in a
neutral leaf module so memory/compaction and tool-execution consumers can read
and strip the seq without importing the heavyweight rebuilder.
"""

from typing import Any

# Reserved key carrying a message's source conversation-part seq on the
# message dict itself. ``None``/absent means "no DB part seq" (a freshly
# appended user turn, an injected summary, a synthesized placeholder). It is
# an internal bookkeeping field for memory compaction / checkpoint coverage —
# it must NEVER reach an LLM request payload (see ``strip_seq_keys``).
SEQ_KEY = "_seq"


def message_seq(message: dict[str, Any]) -> int | None:
    """Read the source conversation-part seq stamped on a message dict."""
    seq = message.get(SEQ_KEY)
    return seq if isinstance(seq, int) else None


def strip_seq_keys(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of ``messages`` with the reserved ``_seq`` key removed.

    Called at every LLM boundary so the internal seq bookkeeping never reaches
    a provider request. Messages without the key are passed through by identity
    (no copy) so the common no-seq path stays allocation-free.
    """
    return [{k: v for k, v in m.items() if k != SEQ_KEY} if SEQ_KEY in m else m for m in messages]
