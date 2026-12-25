"""Apply a validated process configuration before exercising its runtime consumers."""

from typing import Any

from agentflow_core.config.settings import Settings, settings


def configure_process_settings(monkeypatch: Any, **overrides: Any) -> Settings:
    unknown = overrides.keys() - Settings.model_fields.keys()
    if unknown:
        raise KeyError(f"Unknown process settings: {sorted(unknown)}")
    configured = Settings(_env_file=None, **{**settings.model_dump(), **overrides})
    for name in overrides:
        value = getattr(configured, name)
        monkeypatch.setattr(settings, name, value)
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    return configured


def reset_process_settings(monkeypatch: Any, *names: str) -> Settings:
    return configure_process_settings(
        monkeypatch, **{name: Settings.model_fields[name].get_default(call_default_factory=True) for name in names}
    )
