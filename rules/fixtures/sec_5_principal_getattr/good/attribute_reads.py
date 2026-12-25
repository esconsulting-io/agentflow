# path: agentflow_core/execution/example.py
from agentflow_core.identity.principal import AuthenticatedPrincipal


def is_runtime(principal: AuthenticatedPrincipal | None) -> bool:
    return principal is not None and principal.is_runtime_session


def requested(request: object, field_name: str) -> object:
    # A dynamic field name on a non-principal is not a principal read.
    return getattr(request, field_name, None)


def role_of(executable: object) -> object:
    return getattr(executable, "role", None)
