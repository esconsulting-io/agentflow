import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.models.events import Event


def render(rows: list["Event"]) -> str:
    return json.dumps(rows)
