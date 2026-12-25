"""Unit tests for ``fold_thinking_delta``.

Anthropic streaming emits ``thinking_blocks`` as partial frames: text-only
chunks during the thinking window, then a signature-bearing chunk at the
end. Anthropic rejects assistant turns that carry ``tool_use`` without the
matching signed thinking block on the next turn, so the folder must
combine partial frames before the next request — losing the text or the
signature silently downgrades extended thinking.
"""

from types import SimpleNamespace

from agentflow_core.llm.providers.reasoning import fold_thinking_delta


def _fold(deltas):
    buffer: list[dict] = []
    pending: list[str] = []
    for delta_blocks in deltas:
        fold_thinking_delta(delta_blocks, pending_text=pending, buffer=buffer)
    return buffer, pending


def test_combines_text_deltas_with_trailing_signature():
    buffer, pending = _fold(
        [
            [{"type": "thinking", "thinking": "Hmm, "}],
            [{"type": "thinking", "thinking": "the user wants "}],
            [{"type": "thinking", "thinking": "Salesforce data."}],
            [{"type": "thinking", "thinking": "", "signature": "EqoBCkg..."}],
        ]
    )
    assert buffer == [
        {
            "type": "thinking",
            "thinking": "Hmm, the user wants Salesforce data.",
            "signature": "EqoBCkg...",
        }
    ]
    assert pending == []


def test_signature_arriving_with_final_text_chunk_is_folded():
    buffer, _ = _fold(
        [
            [{"type": "thinking", "thinking": "Step one. "}],
            [{"type": "thinking", "thinking": "Step two.", "signature": "sig_abc"}],
        ]
    )
    assert buffer == [
        {
            "type": "thinking",
            "thinking": "Step one. Step two.",
            "signature": "sig_abc",
        }
    ]


def test_signature_without_summary_is_preserved_for_hidden_thinking_replay():
    buffer, pending = _fold([[{"type": "thinking", "thinking": "", "signature": "sig_hidden"}]])

    assert buffer == [{"type": "thinking", "thinking": "", "signature": "sig_hidden"}]
    assert pending == []


def test_redacted_blocks_emitted_as_is_and_flush_pending_text():
    buffer, pending = _fold(
        [
            [{"type": "thinking", "thinking": "partial text with no signature"}],
            [{"type": "redacted_thinking", "data": "encrypted_payload"}],
            [{"type": "thinking", "thinking": "resumed."}],
            [{"type": "thinking", "thinking": "", "signature": "sig_final"}],
        ]
    )
    assert buffer == [
        {"type": "redacted_thinking", "data": "encrypted_payload"},
        {"type": "thinking", "thinking": "resumed.", "signature": "sig_final"},
    ]
    assert pending == []


def test_multiple_signed_blocks_in_one_stream():
    buffer, _ = _fold(
        [
            [{"type": "thinking", "thinking": "first block"}],
            [{"type": "thinking", "thinking": "", "signature": "sig_1"}],
            [{"type": "thinking", "thinking": "second block"}],
            [{"type": "thinking", "thinking": "", "signature": "sig_2"}],
        ]
    )
    assert buffer == [
        {"type": "thinking", "thinking": "first block", "signature": "sig_1"},
        {"type": "thinking", "thinking": "second block", "signature": "sig_2"},
    ]


def test_orphan_text_without_signature_is_dropped():
    # Stream ends without a final signature frame — e.g., truncated mid
    # thinking block. The signed-block contract can't be honoured, so we
    # drop the orphan rather than forwarding a malformed block.
    buffer, pending = _fold(
        [
            [{"type": "thinking", "thinking": "started thinking but got cut off"}],
        ]
    )
    assert buffer == []
    assert pending == ["started thinking but got cut off"]


def test_accepts_pydantic_like_delta_entries():
    # LiteLLM sometimes hands us pydantic model instances instead of plain
    # dicts. Anything with a ``model_dump`` method should be coerced.
    class _Block:
        def __init__(self, payload):
            self._payload = payload

        def model_dump(self):
            return self._payload

    buffer, _ = _fold(
        [
            [_Block({"type": "thinking", "thinking": "via pydantic"})],
            [_Block({"type": "thinking", "thinking": "", "signature": "sig_pyd"})],
        ]
    )
    assert buffer == [
        {
            "type": "thinking",
            "thinking": "via pydantic",
            "signature": "sig_pyd",
        }
    ]


def test_none_and_empty_deltas_are_noops():
    buffer, pending = _fold([None, [], [{}]])
    assert buffer == []
    assert pending == []


def test_ignores_unknown_block_types():
    # Unknown types are skipped without corrupting pending state or the buffer.
    buffer, pending = _fold(
        [
            [{"type": "thinking", "thinking": "kept"}],
            [{"type": "future_kind", "thinking": "ignored"}],
            [{"type": "thinking", "thinking": "", "signature": "sig_kept"}],
        ]
    )
    assert buffer == [
        {"type": "thinking", "thinking": "kept", "signature": "sig_kept"},
    ]
    assert pending == []


def test_rejects_raw_entries_without_model_dump_or_dict_shape():
    # A bare object with neither dict interface nor model_dump should be
    # skipped (defensive — LiteLLM never does this, but we shouldn't
    # crash if it ever does).
    buffer, pending = _fold([[SimpleNamespace(thinking="no dump method")]])
    assert buffer == []
    assert pending == []
