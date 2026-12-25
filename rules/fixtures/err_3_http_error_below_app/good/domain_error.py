# path: agentflow_core/services/thing_service.py
from agentflow_core.domain_errors import DomainOperationError


def load(thing_id: str) -> None:
    raise DomainOperationError("not_found", "missing")
