"""Rank canonical evidence units without filtering bad or duplicate primary hits."""

from dataclasses import dataclass
from math import log2


@dataclass(frozen=True)
class EvidenceRankingSlot:
    primary_rank: int
    unit_id: str | None
    grade: int


@dataclass(frozen=True)
class EvidenceRankingScore:
    ndcg: float
    slots: list[EvidenceRankingSlot]
    ideal_grades: list[int]


def evidence_unit_ndcg(
    primary_hits: list[dict[str, int]], ideal_units: dict[str, int], *, k: int = 5
) -> EvidenceRankingScore:
    """Evaluate the first k canonical ranking slots against a frozen gold bank.

    Each primary hit contributes its previously unseen supported units. Units
    tied within a hit follow the frozen ideal order, never the predicted grades.
    A hit with no novel evidence keeps one zero-gain slot, so irrelevant results
    and repeated evidence cannot disappear from the ranking. Multiple units in
    one hit expand into multiple slots; their original primary rank is retained.
    The ideal denominator depends only on gold units, never returned chunks.
    """
    if type(k) is not int or k <= 0:
        raise ValueError("Ranking cutoff must be a positive integer")
    if not ideal_units or any(type(grade) is not int or not 1 <= grade <= 3 for grade in ideal_units.values()):
        raise ValueError("Frozen ideal units must have grades from 1 through 3")
    order = sorted(ideal_units, key=lambda unit: -ideal_units[unit])
    slots = []
    seen = set()
    for rank, hit in enumerate(primary_hits, 1):
        if not set(hit) <= set(ideal_units):
            raise ValueError("Ranked evidence must identify declared gold units")
        if any(type(grade) is not int or not 0 <= grade <= ideal_units[unit] for unit, grade in hit.items()):
            raise ValueError("Ranked grades must respect the frozen gold relevance")
        novel = [unit for unit in order if hit.get(unit, 0) > 0 and unit not in seen]
        if not novel:
            slots.append(EvidenceRankingSlot(rank, None, 0))
        for unit in novel:
            slots.append(EvidenceRankingSlot(rank, unit, hit[unit]))
            seen.add(unit)
    ideal = [ideal_units[unit] for unit in order[:k]]
    dcg = sum((2**slot.grade - 1) / log2(position + 2) for position, slot in enumerate(slots[:k]))
    ideal_dcg = sum((2**grade - 1) / log2(position + 2) for position, grade in enumerate(ideal))
    return EvidenceRankingScore(dcg / ideal_dcg, slots[:k], ideal)
