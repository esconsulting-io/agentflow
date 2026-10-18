"""Keep retrieval ranking failures visible despite source-unit deduplication."""

from math import log2

import pytest

from scripts.eval.kb_ranking import evidence_unit_ndcg

pytestmark = pytest.mark.unit


def test_four_irrelevant_hits_do_not_turn_the_only_relevant_hit_into_rank_one():
    result = evidence_unit_ndcg([{}, {}, {}, {}, {"required": 3}], {"required": 3})
    assert result.ndcg == pytest.approx(1 / log2(6))
    assert [slot.primary_rank for slot in result.slots] == [1, 2, 3, 4, 5]
    assert [slot.unit_id for slot in result.slots] == [None, None, None, None, "required"]


def test_duplicate_evidence_consumes_a_slot_without_extra_gain_or_grade_upgrade():
    result = evidence_unit_ndcg([{"first": 2}, {"first": 3}, {"second": 3}], {"first": 3, "second": 3})
    assert result.ndcg == pytest.approx((3 + 7 / 2) / (7 + 7 / log2(3)))
    assert [(slot.unit_id, slot.grade) for slot in result.slots] == [("first", 2), (None, 0), ("second", 3)]


def test_chunking_does_not_change_the_frozen_ideal_or_credit_for_complete_units():
    gold = {"first": 3, "second": 3, "context": 1}
    together = evidence_unit_ndcg([{"second": 3, "context": 1, "first": 3}], gold)
    separate = evidence_unit_ndcg([{"first": 3}, {"second": 3}, {"context": 1}], gold)
    assert together.ndcg == separate.ndcg == 1
    assert together.ideal_grades == separate.ideal_grades == [3, 3, 1]
    assert [slot.unit_id for slot in together.slots] == ["first", "second", "context"]
    assert [slot.primary_rank for slot in together.slots] == [1, 1, 1]


def test_lower_grade_support_cannot_receive_full_essential_evidence_credit():
    result = evidence_unit_ndcg([{"required": 2}], {"required": 3})
    assert result.ndcg == pytest.approx(3 / 7)


@pytest.mark.parametrize(
    "hits,gold,k,error",
    [
        ([{"invented": 3}], {"required": 3}, 5, "Ranked evidence must identify declared gold units"),
        ([{"context": 3}], {"context": 1}, 5, "Ranked grades must respect the frozen gold relevance"),
        ([{"required": True}], {"required": 3}, 5, "Ranked grades must respect the frozen gold relevance"),
        ([], {}, 5, "Frozen ideal units must have grades from 1 through 3"),
        ([], {"required": 3}, True, "Ranking cutoff must be a positive integer"),
    ],
)
def test_invalid_ranking_contracts_fail_instead_of_producing_a_plausible_score(hits, gold, k, error):
    with pytest.raises(ValueError, match=f"^{error}$"):
        evidence_unit_ndcg(hits, gold, k=k)
