"""Settings field contracts (CFG-1, CFG-3), ratcheted against verification/settings_contract_baseline.json.

A field listed in the baseline may stay as it is; a field that is not listed must meet the contract. A baseline
entry that no longer applies (the field was fixed or removed) fails, so the lists only shrink.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

from pydantic import SecretStr

from agentflow_core.config.settings import Settings

_BASELINE = json.loads(
    (Path(__file__).parents[3] / "verification" / "settings_contract_baseline.json").read_text(encoding="utf-8")
)
_SECRET_NAME = re.compile(r"SECRET|PASSWORD|TOKEN|_KEY$")
# Names the secret pattern matches that hold no secret: identifiers, prefixes and durations.
_NOT_SECRETS = frozenset(
    {
        "AGENTFLOW_SECRET_PREFIX",
        "BEDROCK_API_KEY_SECRET_ID",
        "SECRETS_CACHE_TTL_SEC",
        "AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS",
        "AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS",
        "AGENT_MCP_OIDC_TOKEN_ENDPOINT",
    }
)


def _undocumented() -> set[str]:
    return {name for name, field in Settings.model_fields.items() if not (field.description or "").strip()}


def _plain_secrets() -> set[str]:
    return {
        name
        for name, field in Settings.model_fields.items()
        if _SECRET_NAME.search(name) and name not in _NOT_SECRETS and SecretStr not in _annotation_types(field)
    }


def _annotation_types(field) -> set[object]:
    annotation = field.annotation
    return {annotation, *getattr(annotation, "__args__", ())}


def test_every_new_settings_field_has_a_description() -> None:
    baseline = set(_BASELINE["undocumented_fields"])
    new = sorted(_undocumented() - baseline)
    assert not new, f"Settings fields need Field(description=...): {new}"
    stale = sorted(baseline - _undocumented())
    assert not stale, f"Remove fixed or deleted fields from undocumented_fields in the baseline: {stale}"


def test_every_new_secret_setting_is_secretstr() -> None:
    baseline = set(_BASELINE["plain_str_secrets"])
    new = sorted(_plain_secrets() - baseline)
    assert not new, (
        f"Secret settings must be typed SecretStr (or added to _NOT_SECRETS if the name holds no secret): {new}"
    )
    stale = sorted(baseline - _plain_secrets())
    assert not stale, f"Remove fixed or deleted fields from plain_str_secrets in the baseline: {stale}"


def test_secret_settings_never_render_their_value(monkeypatch) -> None:
    secret_fields = sorted(
        name for name in Settings.model_fields if _SECRET_NAME.search(name) and name not in _NOT_SECRETS
    )
    assert secret_fields
    value = "deadbeef" * 8  # a valid ENCRYPTION_KEY too, so every secret field accepts it
    for name in secret_fields:
        monkeypatch.setenv(name, value)
    loaded = Settings(_env_file=None)

    for name in secret_fields:
        field_value = getattr(loaded, name)
        assert isinstance(field_value, SecretStr), name
        assert field_value.get_secret_value() == value, name
    assert value not in repr(loaded)
    assert value not in str(loaded)
    assert value not in loaded.model_dump_json()
