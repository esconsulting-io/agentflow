from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config


def test_upgrade_records_stopped_question_revision_without_backfilling_markers() -> None:
    root = Path(__file__).resolve().parents[3]
    output = StringIO()
    config = Config(str(root / "alembic.ini"), output_buffer=output)
    config.set_main_option("script_location", str(root / "agentflow_core" / "migrations"))

    command.upgrade(config, "0391_automation_chart_shared:0392_stopped_question_markers", sql=True)

    sql = output.getvalue()
    assert "UPDATE conversation_markers" not in sql
    assert "UPDATE alembic_version SET version_num='0392_stopped_question_markers'" in sql
