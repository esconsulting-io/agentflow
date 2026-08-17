"""Unit tests for scenario change report helpers."""

from scripts.eval.scenario_change_report.diff import word_diff_markup
from scripts.eval.scenario_change_report.models import ChangeReport, ScenarioChange, merge_reports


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


def test_merge_reports_preserves_order() -> None:
    first = ChangeReport(
        title="CORE-100 Scenario Changes",
        subtitle="Batch 001",
        scenarios=[
            ScenarioChange(
                scenario_id="core_a_01",
                explanation="first",
                prompt_before="a",
                prompt_after="b",
                reference_before="c",
                reference_after="d",
            )
        ],
    )
    second = ChangeReport(
        title="CORE-100 Scenario Changes",
        subtitle="Batch 002",
        scenarios=[
            ScenarioChange(
                scenario_id="core_b_01",
                explanation="second",
                prompt_before="e",
                prompt_after="f",
                reference_before="g",
                reference_after="h",
            )
        ],
    )
    merged = merge_reports([first, second], title="CORE-100 Scenario Changes", subtitle="Batch 001 · Batch 002")
    assert merged.title == "CORE-100 Scenario Changes"
    assert merged.subtitle == "Batch 001 · Batch 002"
    assert [scenario.scenario_id for scenario in merged.scenarios] == ["core_a_01", "core_b_01"]
