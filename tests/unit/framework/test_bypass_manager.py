from __future__ import annotations

import sys

from framework.models.approval_models import ApprovalRequest, EnvironmentType
from framework.services.bypass_manager import APPROVALS_TEST_BYPASS_ENV, BypassManager


def _approval_request() -> ApprovalRequest:
    return ApprovalRequest(tool_id="tool-1", tool_name="dangerous_tool", arguments={})


def test_bypass_manager_does_not_infer_test_mode_from_pytest(monkeypatch):
    monkeypatch.delenv(APPROVALS_TEST_BYPASS_ENV, raising=False)
    monkeypatch.delenv("AGENTFLOW_BYPASS_APPROVAL", raising=False)

    manager = BypassManager()

    assert manager._is_test_environment() is False
    should_bypass, reason = manager.should_bypass_approval(_approval_request())
    assert should_bypass is False
    assert reason is None


def test_bypass_manager_does_not_treat_package_runner_as_script(monkeypatch):
    monkeypatch.delenv(APPROVALS_TEST_BYPASS_ENV, raising=False)
    monkeypatch.delenv("AGENTFLOW_BYPASS_APPROVAL", raising=False)
    monkeypatch.setattr(sys, "argv", ["/venv/lib/python3.11/site-packages/pytest/__main__.py", "tests/"])

    manager = BypassManager()

    assert manager.get_bypass_context().environment != EnvironmentType.SCRIPT
    should_bypass, reason = manager.should_bypass_approval(_approval_request())
    assert should_bypass is False
    assert reason is None


def test_bypass_manager_test_mode_requires_explicit_env_flag(monkeypatch):
    monkeypatch.setenv(APPROVALS_TEST_BYPASS_ENV, "true")
    monkeypatch.delenv("AGENTFLOW_BYPASS_APPROVAL", raising=False)

    manager = BypassManager()

    context = manager.get_bypass_context()
    assert context.environment == EnvironmentType.TEST
    should_bypass, reason = manager.should_bypass_approval(_approval_request())
    assert should_bypass is True
    assert reason == "Bypassed in test mode"
