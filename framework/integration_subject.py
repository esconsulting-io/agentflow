"""Identity shared by integration requests and eval environment resolvers."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SharedIntegrationSubject:
    tenant_id: str | None
    user_id: str
