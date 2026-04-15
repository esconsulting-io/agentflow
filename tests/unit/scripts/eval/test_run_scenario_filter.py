from __future__ import annotations

import pytest

from scripts.eval.models import EvalDataset
from scripts.eval.run import _filter_datasets_by_scenario_id

pytestmark = pytest.mark.unit


def _dataset(dataset_id: str) -> EvalDataset:
    return EvalDataset(id=dataset_id, source_conversation_id="conv", turns=[])


def test_filter_datasets_by_scenario_id_returns_all_when_none():
    datasets = [_dataset("a"), _dataset("b")]
    assert _filter_datasets_by_scenario_id(datasets, None) == datasets


def test_filter_datasets_by_scenario_id_returns_only_match():
    datasets = [_dataset("a"), _dataset("b")]
    filtered = _filter_datasets_by_scenario_id(datasets, "b")
    assert [dataset.id for dataset in filtered] == ["b"]


def test_filter_datasets_by_scenario_id_raises_when_missing():
    datasets = [_dataset("a")]
    with pytest.raises(ValueError, match="scenario_id='missing' not found"):
        _filter_datasets_by_scenario_id(datasets, "missing")
