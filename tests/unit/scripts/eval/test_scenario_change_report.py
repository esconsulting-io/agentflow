"""Unit tests for scenario change report helpers."""

from scripts.eval.scenario_change_report.diff import word_diff_markup


def test_word_diff_markup_unchanged() -> None:
    assert word_diff_markup("same text", "same text") == "same text"


def test_word_diff_markup_tracks_word_change() -> None:
    markup = word_diff_markup("Reassign Acme Corp to me.", "Reassign Acme Corp to Alex Morgan.")
    assert "<strike>" in markup
    assert "<u>" in markup
    assert "me." in markup
    assert "Alex Morgan." in markup


def test_word_diff_markup_rewrite_uses_block_style() -> None:
    markup = word_diff_markup("old long reference", "completely new reference")
    assert "<strike>" in markup
    assert "<u>" in markup
