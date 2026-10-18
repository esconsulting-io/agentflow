"""Protect actual-context precision from metadata and JSON escaping mistakes."""

import json

import pytest
import tiktoken

from scripts.eval.kb_annotations import source_segments
from scripts.eval.kb_evidence_tokens import relevant_json_token_ids

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("label", ["révenue", "révenue <|endoftext|>"])
def test_source_credit_tracks_json_escapes_unicode_and_excludes_matching_metadata(label):
    content = f'Unused path C:\\docs\\source "quoted"\nCash "{label}" €136,162'
    view = {
        "documents": {"source": {"document_title": f'Cash "{label}" €136,162'}},
        "results": [{"chunks": [{"citation_id": "one", "content": content}]}],
    }
    payload = json.dumps(view, ensure_ascii=False, sort_keys=True)
    encoding = tiktoken.get_encoding("o200k_base")
    relevant_segments = [segment.id for segment in source_segments(content) if segment.start > content.index("\n")]
    token_ids = relevant_json_token_ids(payload, {"one": relevant_segments}, encoding)
    tokens = encoding.encode_ordinary(payload)
    selected = encoding.decode([tokens[i] for i in sorted(token_ids)])
    assert "Cash" in selected and "révenue" in selected and "€136,162" in selected
    assert "Unused" not in selected and "docs" not in selected
    assert min(token_ids) > len(encoding.encode_ordinary(payload[: payload.index('"results":')]))
    assert len(token_ids) < len(tokens)


def test_repeated_passages_have_distinct_token_positions_and_full_context_cost():
    view = {
        "results": [
            {"chunks": [{"citation_id": "one", "content": "Required fact."}]},
            {"chunks": [{"citation_id": "two", "content": "Required fact."}]},
        ]
    }
    payload = json.dumps(view, ensure_ascii=False, sort_keys=True)
    encoding = tiktoken.get_encoding("o200k_base")
    first = relevant_json_token_ids(payload, {"one": [1], "two": []}, encoding)
    second = relevant_json_token_ids(payload, {"one": [], "two": [1]}, encoding)
    both = relevant_json_token_ids(payload, {"one": [1], "two": [1]}, encoding)
    assert first.isdisjoint(second)
    assert both == first | second
    assert len(both) == 2 * len(first)
    assert len(encoding.encode(payload)) > len(both)


def test_incomplete_passage_annotation_is_a_failure_instead_of_a_partial_score():
    payload = json.dumps({"results": [{"chunks": [{"citation_id": "one", "content": "Fact."}]}]}, sort_keys=True)
    with pytest.raises(ValueError, match="^Every delivered passage requires an evidence annotation$"):
        relevant_json_token_ids(payload, {}, tiktoken.get_encoding("o200k_base"))
