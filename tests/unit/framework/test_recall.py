"""Unit tests for the BM25-lite archival memory scorer."""

import pytest

from framework.memory.recall import search_archival_memory

pytestmark = [pytest.mark.unit]


def test_empty_content_returns_empty_list():
    assert search_archival_memory("", "anything") == []


def test_whitespace_only_content_returns_empty_list():
    assert search_archival_memory("   \n\n   \n", "anything") == []


def test_empty_query_returns_all_non_empty_lines():
    content = "first line\n\nsecond line\n   \nthird line"
    assert search_archival_memory(content, "") == ["first line", "second line", "third line"]


def test_whitespace_only_query_returns_all_non_empty_lines():
    content = "alpha\nbeta"
    assert search_archival_memory(content, "   ") == ["alpha", "beta"]


def test_phrase_match_outranks_pure_token_overlap():
    # Both lines share the tokens "project" and "deadline", but only one
    # contains the phrase "project deadline" verbatim.
    content = "\n".join(
        [
            "the deadline for our shipping project is firm",  # tokens only
            "project deadline confirmed for next quarter",  # phrase match
        ]
    )
    results = search_archival_memory(content, "project deadline")
    assert results[0] == "project deadline confirmed for next quarter"


def test_stemming_matches_plural_query_to_singular_line():
    content = "we kicked off three new projects this quarter\nstandalone item"
    [top] = search_archival_memory(content, "project")
    assert top == "we kicked off three new projects this quarter"


def test_stemming_matches_singular_query_to_plural_line():
    content = "the launch project is on track\nunrelated note"
    [top] = search_archival_memory(content, "projects")
    assert top == "the launch project is on track"


def test_length_normalization_prefers_focused_line():
    short_line = "alpha beta gamma"
    long_line = (
        "alpha beta gamma "
        + "filler one two three four five six seven eight nine ten "
        + "eleven twelve thirteen fourteen fifteen sixteen seventeen"
    )
    content = f"{long_line}\n{short_line}"
    results = search_archival_memory(content, "alpha beta gamma")
    # Both lines contain the phrase, so both get the +1.0 phrase bonus, but
    # the short line's smaller token count yields a larger normalized score.
    assert results[0] == short_line
    assert results[1] == long_line


def test_max_results_truncates_to_top_n():
    content = "\n".join(f"alpha line number {i}" for i in range(20))
    results = search_archival_memory(content, "alpha", max_results=5)
    assert len(results) == 5


def test_zero_overlap_lines_are_excluded():
    content = "\n".join(
        [
            "alpha beta gamma",
            "delta epsilon zeta",
            "alpha eta theta",
        ]
    )
    results = search_archival_memory(content, "alpha")
    assert "delta epsilon zeta" not in results
    assert set(results) == {"alpha beta gamma", "alpha eta theta"}


def test_punctuation_in_query_does_not_break_tokenization():
    content = "q2 launch deadline scheduled\nunrelated note"
    [top] = search_archival_memory(content, "q2-launch")
    assert top == "q2 launch deadline scheduled"


def test_punctuation_in_line_does_not_break_tokenization():
    content = "ship-date: 2026/05/01 (firm)\nholiday picnic notes"
    [top] = search_archival_memory(content, "ship date")
    assert top == "ship-date: 2026/05/01 (firm)"


def test_default_max_results_is_ten():
    content = "\n".join(f"alpha entry {i}" for i in range(25))
    results = search_archival_memory(content, "alpha")
    assert len(results) == 10


def test_short_query_tokens_are_ignored_but_phrase_still_matches():
    # "to" and "do" are below the 3-char minimum, so they contribute no
    # token overlap. The phrase bonus alone should still surface the line.
    content = "things to do today\ncompletely unrelated text"
    [top] = search_archival_memory(content, "to do")
    assert top == "things to do today"


def test_phrase_match_works_when_line_has_no_long_tokens():
    # All tokens in "i am ok" are below the 3-char minimum, so the line
    # produces zero stemmed tokens. The phrase match must still find it —
    # otherwise short-but-real lines silently disappear from recall.
    content = "i am ok\ncompletely unrelated text"
    [top] = search_archival_memory(content, "i am")
    assert top == "i am ok"


def test_results_are_ordered_by_descending_score():
    content = "\n".join(
        [
            "alpha beta",  # 2 token matches, short -> high score
            "alpha only here",  # 1 token match
            "alpha beta gamma delta epsilon zeta eta theta iota kappa",  # 2 matches but long
        ]
    )
    results = search_archival_memory(content, "alpha beta")
    assert results[0] == "alpha beta"
