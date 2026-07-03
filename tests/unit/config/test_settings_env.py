from __future__ import annotations

import pytest


def test_env_bool_uses_default_for_unset_or_blank_values(monkeypatch):
    from config import settings as config_settings

    monkeypatch.delenv("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", raising=False)
    assert config_settings._env_bool("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", default=True) is True

    monkeypatch.setenv("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", "")
    assert config_settings._env_bool("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", default=False) is False


def test_env_bool_rejects_ambiguous_values(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setenv("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", "maybe")
    with pytest.raises(ValueError, match="AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED"):
        config_settings._env_bool("AGENTFLOW_SYNCLY_CONTENT_PACK_ENABLED", default=True)
