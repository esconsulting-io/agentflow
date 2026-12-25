import pytest

from agentflow_core.scripts import db_downgrade
from rules.mig_migration_lint import WATERMARK


def test_frozen_heads_are_revisions_at_or_below_the_watermark() -> None:
    above = f"{WATERMARK + 1:04d}_new_table"
    at = f"{WATERMARK:04d}_frozen"
    assert db_downgrade.frozen_heads((above,)) == []
    assert db_downgrade.frozen_heads((at, above)) == [at]
    assert db_downgrade.frozen_heads(("legacy_unnumbered",)) == ["legacy_unnumbered"]


@pytest.mark.parametrize(("force", "expected_calls"), [(False, []), (True, ["-1"])])
def test_frozen_history_is_refused_unless_forced(monkeypatch, force, expected_calls) -> None:
    calls: list[str] = []
    monkeypatch.setattr(db_downgrade, "current_heads", lambda _config: (f"{WATERMARK:04d}_frozen",))
    monkeypatch.setattr(db_downgrade.command, "downgrade", lambda _config, target: calls.append(target))
    exit_code = db_downgrade.main(["--force"] if force else [])
    assert exit_code == (0 if force else 2)
    assert calls == expected_calls


def test_revisions_above_the_watermark_step_back_one(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(db_downgrade, "current_heads", lambda _config: (f"{WATERMARK + 1:04d}_new_table",))
    monkeypatch.setattr(db_downgrade.command, "downgrade", lambda _config, target: calls.append(target))
    assert db_downgrade.main([]) == 0
    assert calls == ["-1"]
