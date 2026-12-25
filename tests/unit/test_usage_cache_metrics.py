from __future__ import annotations

from agentflow_core.billing import usage_cache_metrics


def test_uncached_input_tokens_clamps_and_logs_inconsistent_cache_counters(monkeypatch):
    warnings: list[dict[str, object]] = []

    def _warning(msg, *, event=None, data=None, **kwargs):
        warnings.append({"msg": msg, "event": event, "data": data, "kwargs": kwargs})

    monkeypatch.setattr(usage_cache_metrics.logger, "warning", _warning)

    assert usage_cache_metrics.uncached_input_tokens(input_tokens=10, cached_tokens=9, cache_write_tokens=4) == 0
    assert warnings == [
        {
            "msg": "Usage cache token counters exceed input tokens; clamping uncached input tokens to zero",
            "event": "usage.cache_tokens_exceed_input",
            "data": {"input_tokens": 10, "cached_tokens": 9, "cache_write_tokens": 4},
            "kwargs": {},
        }
    ]


def test_uncached_input_tokens_subtracts_cache_counters_without_warning(monkeypatch):
    def _warning(*args, **kwargs):
        raise AssertionError("warning should not be logged for consistent cache counters")

    monkeypatch.setattr(usage_cache_metrics.logger, "warning", _warning)

    assert usage_cache_metrics.uncached_input_tokens(input_tokens=10, cached_tokens=3, cache_write_tokens=2) == 5
