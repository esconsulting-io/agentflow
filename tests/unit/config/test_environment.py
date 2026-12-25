import pytest

from agentflow_core.config import environment as envvars


def test_values_are_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DD_SERVICE", raising=False)
    assert envvars.DD_SERVICE.get() is None
    assert envvars.DD_SERVICE.get("agentflow") == "agentflow"

    monkeypatch.setenv("DD_SERVICE", "api")
    assert envvars.DD_SERVICE.get("agentflow") == "api"
    assert envvars.read_env("DD_SERVICE") == "api"
    assert envvars.process_environment()["DD_SERVICE"] == "api"


def test_require_raises_like_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_ADMIN_KEY", raising=False)
    with pytest.raises(KeyError):
        envvars.OPENAI_ADMIN_KEY.require()


def test_each_variable_is_declared_once_under_its_own_name_with_a_description() -> None:
    declared = {name: value for name, value in vars(envvars).items() if isinstance(value, envvars.EnvVar)}

    assert declared
    assert all(variable.name == name for name, variable in declared.items())
    assert all(variable.description.strip() for variable in declared.values())
