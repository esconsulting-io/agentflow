# path: framework/services/thing_service.py
from framework.domain_errors import DomainOperationError


def load(thing_id: str) -> None:
    raise DomainOperationError("not_found", "missing")
