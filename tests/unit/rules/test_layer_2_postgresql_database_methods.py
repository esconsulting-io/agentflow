from dataclasses import replace
from pathlib import Path
import textwrap

from rules import layer_2_postgresql_database_methods as rule
from rules.engine import core
from rules.engine.repo import Repo

KEY = f"{rule.CLASS_FILE}::{rule.CLASS_NAME}"


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


def _tree(root: Path, *, extra_method: str = "") -> None:
    _write(
        root,
        "agentflow_core/database/_reads_mixin.py",
        """
        class _ReadsMixin:
            async def get_agent(self, agent_id): ...
            async def list_agents(self): ...
            def _helper(self): ...
        """,
    )
    _write(
        root,
        rule.CLASS_FILE,
        f"""
        from agentflow_core.database._reads_mixin import _ReadsMixin


        class _Local:
            def close(self): ...


        class {rule.CLASS_NAME}(_ReadsMixin, _Local, object):
            def __init__(self): ...

            @property
            def engine(self): ...

            async def get_agent(self, agent_id): ...  # overrides the mixin: one name, counted once

            async def _private(self): ...
            {extra_method}
        """,
    )


def test_counts_public_methods_of_the_class_and_its_in_repo_bases(tmp_path: Path) -> None:
    _tree(tmp_path)

    findings = list(rule.run(Repo(tmp_path)))

    assert rule.public_methods(Repo(tmp_path)) == {"get_agent", "list_agents", "close", "engine"}
    assert [(f.rule, f.path, f.baseline_key, f.value) for f in findings] == [(rule.RULE.id, rule.CLASS_FILE, KEY, 4)]


def test_a_new_public_method_exceeds_the_baselined_count(tmp_path: Path) -> None:
    _tree(tmp_path, extra_method="async def save_agent(self, agent): ...")
    current = core.measure(list(rule.run(Repo(tmp_path))), {rule.RULE.id: rule.RULE})

    ratchet = replace(rule.RULE, mode="ratchet")
    regressions = core.regressions(current, {rule.RULE.id: {KEY: 4}}, [ratchet])

    assert [(r.id, key, value, limit) for r, key, value, limit in regressions] == [(rule.RULE.id, KEY, 5, 4)]


def test_moving_a_method_out_lowers_the_count(tmp_path: Path) -> None:
    _tree(tmp_path)
    _write(
        tmp_path, "agentflow_core/database/_reads_mixin.py", "class _ReadsMixin:\n    async def get_agent(self): ...\n"
    )
    current = core.measure(list(rule.run(Repo(tmp_path))), {rule.RULE.id: rule.RULE})

    ratchet = replace(rule.RULE, mode="ratchet")
    updated, _changed, _seeded = core.updated_baseline({rule.RULE.id: ratchet}, {rule.RULE.id: {KEY: 4}}, current, {})

    assert current[rule.RULE.id] == {KEY: 3}
    assert updated[rule.RULE.id] == {KEY: 3}


def test_no_finding_without_the_class(tmp_path: Path) -> None:
    assert list(rule.run(Repo(tmp_path))) == []


def test_blocking_rule_rejects_even_one_method_despite_a_stale_baseline(tmp_path: Path) -> None:
    _write(tmp_path, rule.CLASS_FILE, f"class {rule.CLASS_NAME}:\n    def get_agent(self): ...\n")
    current = core.measure(list(rule.run(Repo(tmp_path))), {rule.RULE.id: rule.RULE})

    assert rule.RULE.mode == "block"
    assert core.regressions(current, {rule.RULE.id: {KEY: 4}}, [rule.RULE]) == [(rule.RULE, KEY, 1, 0)]
