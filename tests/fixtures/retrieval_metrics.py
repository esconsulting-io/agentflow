"""Single-answer and graded multi-answer ranking metrics for labelled offline fixtures."""

import math


def labelled_relevance_metrics(rankings: list[list[str]], judgments: list[dict[str, int]]) -> dict[str, float]:
    """Macro-average multi-answer recall and graded nDCG; misses remain in the query denominator."""
    if not rankings or len(rankings) != len(judgments):
        raise ValueError("Rankings and judgments must contain the same nonzero number of queries")
    scores = dict.fromkeys(("hit@1", "mrr", "recall@5", "recall@10", "ndcg@5", "ndcg@10"), 0.0)
    for ranked, gold in zip(rankings, judgments, strict=True):
        if not gold or any(grade <= 0 for grade in gold.values()) or len(set(ranked)) != len(ranked):
            raise ValueError("Every query needs positive judgments and unique ranked result identities")
        relevant_ranks = [index for index, identity in enumerate(ranked, 1) if identity in gold]
        scores["hit@1"] += bool(relevant_ranks and relevant_ranks[0] == 1)
        scores["mrr"] += 1 / relevant_ranks[0] if relevant_ranks else 0
        for k in (5, 10):
            scores[f"recall@{k}"] += sum(rank <= k for rank in relevant_ranks) / len(gold)
            dcg = sum(
                (2 ** gold.get(identity, 0) - 1) / math.log2(index + 2) for index, identity in enumerate(ranked[:k])
            )
            ideal = sum(
                (2**grade - 1) / math.log2(index + 2)
                for index, grade in enumerate(sorted(gold.values(), reverse=True)[:k])
            )
            scores[f"ndcg@{k}"] += dcg / ideal
    return {key: value / len(rankings) for key, value in scores.items()}


def relevance_metrics(ranks: list[int | None]) -> dict[str, float]:
    """Recall and normalized discounted gain for this corpus's one labelled answer per query."""
    metrics = {
        "hit@1": sum(rank == 1 for rank in ranks) / len(ranks),
        "mrr": sum(1 / rank for rank in ranks if rank is not None) / len(ranks),
    }
    for k in (5, 10):
        metrics[f"recall@{k}"] = sum(rank is not None and rank <= k for rank in ranks) / len(ranks)
        metrics[f"ndcg@{k}"] = sum(1 / math.log2(rank + 1) for rank in ranks if rank is not None and rank <= k) / len(
            ranks
        )
    return metrics
