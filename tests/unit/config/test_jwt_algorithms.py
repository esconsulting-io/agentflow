"""AUTH0_ALGORITHMS and AUTH_SERVICE_ALGORITHMS accept only asymmetric JWT algorithms."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.config.settings import Settings


@pytest.mark.parametrize("field", ["AUTH0_ALGORITHMS", "AUTH_SERVICE_ALGORITHMS"])
def test_defaults_are_rs256(field: str) -> None:
    assert getattr(Settings(), field) == ["RS256"]


@pytest.mark.parametrize("field", ["AUTH0_ALGORITHMS", "AUTH_SERVICE_ALGORITHMS"])
@pytest.mark.parametrize("algorithms", [["RS256", "ES256"], ["PS512"], ["EdDSA"]])
def test_asymmetric_algorithms_are_accepted(field: str, algorithms: list[str]) -> None:
    assert getattr(Settings(**{field: algorithms}), field) == algorithms


@pytest.mark.parametrize("field", ["AUTH0_ALGORITHMS", "AUTH_SERVICE_ALGORITHMS"])
@pytest.mark.parametrize("algorithms", [["HS256"], ["RS256", "HS512"], ["none"]])
def test_symmetric_and_none_algorithms_are_rejected(field: str, algorithms: list[str]) -> None:
    with pytest.raises(ValidationError, match=f"{field} allows only asymmetric algorithms"):
        Settings(**{field: algorithms})


def test_comma_separated_auth0_value_with_hs256_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH0_ALGORITHMS", "RS256,HS256")
    with pytest.raises(ValidationError, match="AUTH0_ALGORITHMS allows only asymmetric algorithms"):
        Settings()
