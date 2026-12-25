"""Runtime session signing configuration shared by issuance and verification."""

from typing import Final

from agentflow_core.config.settings import local_development_features_enabled, settings

RUNTIME_SESSION_TOKEN_USE: Final = "runtime_session"
RUNTIME_LOCAL_SESSION_SECRET = "agentflow-local-runtime-session-secret"


class RuntimeSessionError(RuntimeError):
    """Fail-closed issuance error with the existing HTTP adapter status and detail."""

    def __init__(self, *, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def runtime_session_issuers() -> tuple[str, ...]:
    issuers: list[str] = []
    for issuer in (
        settings.AGENTFLOW_RUNTIME_SESSION_ISSUER,
        "agentflow-runtime",
    ):
        normalized = str(issuer or "").strip()
        if normalized and normalized not in issuers:
            issuers.append(normalized)
    return tuple(issuers)


def runtime_session_audiences() -> tuple[str, ...]:
    audiences: list[str] = []
    for audience in (
        settings.AGENTFLOW_RUNTIME_SESSION_AUDIENCE,
        "agentflow-api",
    ):
        normalized = str(audience or "").strip()
        if normalized and normalized not in audiences:
            audiences.append(normalized)
    return tuple(audiences)


def runtime_session_secret() -> str:
    configured = settings.AGENTFLOW_RUNTIME_SESSION_SECRET
    secret = (configured.get_secret_value() if configured else "").strip()
    if secret:
        return secret
    if local_development_features_enabled():
        return RUNTIME_LOCAL_SESSION_SECRET
    raise RuntimeSessionError(
        status_code=503,
        detail="Runtime session token verification is not configured.",
    )
