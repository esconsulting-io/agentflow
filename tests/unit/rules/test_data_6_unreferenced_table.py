from pathlib import Path

from rules import data_6_unreferenced_table as rule
from rules.engine.repo import Repo

_MODELS = """
class Live(Base):
    __tablename__ = "live_table"

class Mapped(Base):
    __tablename__ = "mapped_table"

class Dead(Base):
    __tablename__ = "dead_table"
"""

_SQL_MANAGED = """
RETIRED_TABLES: dict[str, str] = {
    "retired_table": "retired: nothing reads it",
    "revived_table": "retired: stale entry",
    "missing_table": "retired: never declared",
}
UNREFERENCED_TABLE_ALLOWLIST: dict[str, str] = {
    "trigger_table": "retired: wrong case for this list",
}

def declare(metadata):
    sa.Table("retired_table", metadata)
    sa.Table("revived_table", metadata)
    sa.Table("trigger_table", metadata)
"""


def _repo(tmp_path: Path) -> Repo:
    files = {
        rule.MODELS: _MODELS,
        rule.SQL_MANAGED: _SQL_MANAGED,
        "agentflow_core/database/table_lifecycle.py": "CATALOG = ['dead_table']\n",
        "agentflow_core/live.py": 'QUERY = "SELECT * FROM live_table JOIN revived_table USING (id)"\n',
        "agentflow_core/orm_user.py": "from agentflow_core.database.migration_models import Mapped\n",
        "tests/unit/test_dead.py": 'QUERY = "SELECT * FROM dead_table"\n',
    }
    for path, text in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return Repo(tmp_path)


def test_reports_dead_stale_undeclared_and_wrong_case_entries(tmp_path: Path) -> None:
    findings = {finding.key: finding.message for finding in rule.run(_repo(tmp_path))}

    assert findings == {
        "dead_table": "dead_table: no production code or script reads or writes it",
        "revived_table": "revived_table: listed as unreferenced but code names it",
        "missing_table": "missing_table: allowlisted but not declared",
        "trigger_table": "trigger_table: entry must read 'trigger-maintained: <reason>'",
    }


def test_every_allowlist_case_is_declared() -> None:
    assert set(rule.RULE.waiver_cases) == {"retired", "retained-evidence", "trigger-maintained"}
