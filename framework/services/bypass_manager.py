"""
Bypass manager for approval bypass logic with environment detection.
"""

from collections.abc import Callable
from dataclasses import dataclass
import os
import sys
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalRequest,
    BypassContext,
    EnvironmentType,
)

logger = get_logger()

# Single named type so the dataclass field and the ``add_rule`` parameter
# can't drift apart. A bypass condition inspects the current environment +
# the approval request and returns True iff approval should be skipped.
BypassCondition = Callable[[BypassContext, ApprovalRequest], bool]


@dataclass
class BypassRule:
    """Rule for determining when to bypass approval."""

    name: str
    condition: BypassCondition
    reason: str
    priority: int = 100


class BypassManager:
    """Manager for approval bypass logic with environment detection."""

    def __init__(self):
        self._rules: list[BypassRule] = []
        self._context_cache: BypassContext | None = None
        self._setup_default_rules()

    def _setup_default_rules(self):
        """Set up default bypass rules in priority order."""
        self.add_rule(
            name="env_bypass",
            condition=lambda _ctx, _req: os.getenv("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true",
            reason="Bypassed via AGENTFLOW_BYPASS_APPROVAL environment variable",
            priority=1,
        )
        self.add_rule(
            name="test_mode",
            condition=lambda ctx, _req: ctx.test_mode or ctx.environment == EnvironmentType.TEST,
            reason="Bypassed in test mode",
            priority=2,
        )
        self.add_rule(
            name="force_bypass",
            condition=lambda ctx, _req: ctx.force_bypass,
            reason="Force bypass flag enabled",
            priority=3,
        )
        self.add_rule(
            name="notebook_non_interactive",
            condition=lambda ctx, _req: ctx.environment == EnvironmentType.NOTEBOOK and not ctx.interactive_session,
            reason="Non-interactive notebook execution",
            priority=10,
        )

        # Rule 5: Script execution
        self.add_rule(
            name="script_execution",
            condition=lambda ctx, _req: ctx.environment == EnvironmentType.SCRIPT and not ctx.interactive_session,
            reason="Non-interactive script execution",
            priority=15,
        )

        # Rule 6: Auto-bypass for successful tools (if configured)
        self.add_rule(
            name="auto_bypass_success",
            condition=lambda _ctx, req: req.auto_bypass_internal,
            reason="Auto-bypass enabled for this tool based on success history",
            priority=20,
        )

    def add_rule(self, name: str, condition: BypassCondition, reason: str, priority: int = 100):
        """
        Add a custom bypass rule.

        Args:
            name: Rule identifier
            condition: Function that takes (context, request) and returns bool
            reason: Human-readable reason for bypass
            priority: Rule priority (lower = higher priority)
        """
        rule = BypassRule(name=name, condition=condition, reason=reason, priority=priority)
        self._rules.append(rule)
        # Keep rules sorted by priority
        self._rules.sort(key=lambda r: r.priority)
        logger.debug(f"Added bypass rule '{name}' with priority {priority}")

    def get_bypass_context(self) -> BypassContext:
        """
        Get the current bypass context, with caching for performance.
        """
        if self._context_cache is None:
            self._context_cache = self._detect_environment()
        return self._context_cache

    def should_bypass_approval(self, request: ApprovalRequest) -> tuple[bool, str | None]:
        """
        Determine if approval should be bypassed for a request.

        Args:
            request: The approval request to evaluate

        Returns:
            Tuple of (should_bypass, reason)
        """
        context = self.get_bypass_context()

        # Check if request is already marked as bypassed
        if request.is_bypassed():
            return (
                True,
                request.bypass_reason_internal or "Request pre-marked as bypassed",
            )

        # Evaluate rules in priority order
        for rule in self._rules:
            try:
                if rule.condition(context, request):
                    logger.info(f"Approval bypass triggered by rule '{rule.name}': {rule.reason}")
                    return True, rule.reason
            except (ConnectionError, TimeoutError, ValueError) as e:
                logger.warning(f"Error evaluating bypass rule '{rule.name}': {e}")
                continue

        logger.debug(f"No bypass rules matched for tool {request.tool_name}")
        return False, None

    def _detect_environment(self) -> BypassContext:
        """
        Detect the current execution environment with enhanced detection.
        """
        context = BypassContext()

        # Check for explicit bypass environment variable
        if os.getenv("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true":
            context.force_bypass = True
            context.environment = EnvironmentType.SCRIPT
            logger.info("Force bypass enabled via environment variable")
            return context

        # Detect test environment
        if self._is_test_environment():
            context.environment = EnvironmentType.TEST
            context.test_mode = True
            context.force_bypass = True  # Always bypass in tests
            logger.debug("Detected test environment")
            return context

        # Detect Jupyter notebook
        if self._is_jupyter_environment():
            context.environment = EnvironmentType.NOTEBOOK
            context.interactive_session = self._is_interactive_jupyter()
            logger.debug(f"Detected Jupyter environment (interactive: {context.interactive_session})")

        # Detect script vs API/UI
        elif self._is_script_environment():
            context.environment = EnvironmentType.SCRIPT
            context.interactive_session = False
            logger.debug("Detected script environment")

        # Default to API/UI environment
        else:
            context.environment = EnvironmentType.API
            context.interactive_session = True
            logger.debug("Detected API/UI environment")

        return context

    def _is_test_environment(self) -> bool:
        """Detect if running in a test environment."""
        # Check for pytest
        if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
            return True

        # Check for unittest
        if "unittest" in sys.modules:
            return True

        # Check command line
        if "pytest" in sys.argv[0] or "python -m pytest" in " ".join(sys.argv):
            return True

        # Check for test-specific environment variables
        test_vars = ["CI", "TESTING", "PYTEST_CURRENT_TEST", "UNIT_TEST"]
        return bool(any(os.getenv(var) for var in test_vars))

    def _is_jupyter_environment(self) -> bool:
        """Detect if running in Jupyter notebook/lab."""
        try:
            # Check for IPython kernel
            if "ipykernel" in sys.modules:
                return True

            # Check for Jupyter runtime directory
            if os.getenv("JUPYTER_RUNTIME_DIR") or os.getenv("JUPYTER_DATA_DIR"):
                return True

            # Check for IPython session
            if self._get_ipython_shell() is not None:
                return True

        except (ValueError, TypeError, RuntimeError):
            pass

        return False

    def _is_interactive_jupyter(self) -> bool:
        """Check if Jupyter session is interactive."""
        try:
            ipython = self._get_ipython_shell()
            if ipython is None:
                return False

            # Check if we're in a kernel with active execution
            if hasattr(ipython, "kernel"):
                return True

            # Check for active input/output
            if hasattr(ipython, "execution_count") and ipython.execution_count > 0:
                return True

        except (ValueError, TypeError, RuntimeError):
            pass

        return False

    def _get_ipython_shell(self) -> Any | None:
        ipython_module = sys.modules.get("IPython")
        get_ipython = getattr(ipython_module, "get_ipython", None) if ipython_module is not None else None
        if not callable(get_ipython):
            return None
        return get_ipython()

    def _is_script_environment(self) -> bool:
        """Detect if running as a standalone script."""
        try:
            # Invoked via a .py entrypoint
            if sys.argv and sys.argv[0].endswith(".py"):
                # Common server launchers should NOT be treated as scripts
                argv0 = sys.argv[0].lower()
                return not any(x in argv0 for x in ("uvicorn", "gunicorn", "hypercorn"))
        except (ValueError, TypeError, RuntimeError):
            pass

        # Default: not a script (treat as API/UI unless explicitly detected)
        return False


# Global bypass manager instance
_bypass_manager: BypassManager | None = None


def get_bypass_manager() -> BypassManager:
    """Get the global bypass manager instance."""
    global _bypass_manager
    if _bypass_manager is None:
        _bypass_manager = BypassManager()
    return _bypass_manager


def set_bypass_manager(manager: BypassManager):
    """Set the global bypass manager instance."""
    global _bypass_manager
    _bypass_manager = manager
