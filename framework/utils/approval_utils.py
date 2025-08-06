"""
Approval Utilities

Utility functions for working with approval workflows, including bypass mechanisms
for non-interactive environments like notebooks and scripts.
"""

import os
import logging
from typing import Optional, Dict, Any
from contextlib import contextmanager

logger = logging.getLogger(__name__)


def set_bypass_approval(bypass: bool = True, reason: str = "User override") -> None:
    """
    Set global approval bypass for the current session.
    
    This is useful for notebook environments where interactive approval isn't practical.
    
    Args:
        bypass: Whether to bypass approval
        reason: Reason for bypassing (for audit purposes)
    """
    if bypass:
        os.environ["AGENTFLOW_BYPASS_APPROVAL"] = "true"
        os.environ["AGENTFLOW_BYPASS_REASON"] = reason
        logger.info(f"Approval bypass enabled: {reason}")
    else:
        os.environ.pop("AGENTFLOW_BYPASS_APPROVAL", None)
        os.environ.pop("AGENTFLOW_BYPASS_REASON", None)
        logger.info("Approval bypass disabled")


def is_bypass_enabled() -> bool:
    """Check if approval bypass is currently enabled."""
    return os.environ.get("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true"


def get_bypass_reason() -> Optional[str]:
    """Get the current bypass reason."""
    return os.environ.get("AGENTFLOW_BYPASS_REASON")


@contextmanager
def bypass_approval(reason: str = "Temporary bypass"):
    """
    Context manager for temporarily bypassing approval.
    
    Usage:
        with bypass_approval("Testing in notebook"):
            # Any tool calls in this block will bypass approval
            result = my_tool("some input")
    
    Args:
        reason: Reason for bypassing (for audit purposes)
    """
    # Store original state
    original_bypass = is_bypass_enabled()
    original_reason = get_bypass_reason()
    
    try:
        # Enable bypass
        set_bypass_approval(True, reason)
        yield
    finally:
        # Restore original state
        if original_bypass:
            set_bypass_approval(True, original_reason or "Unknown")
        else:
            set_bypass_approval(False)


def configure_execution_context_for_bypass(
    context: 'ExecutionContext', 
    bypass: bool = True,
    reason: str = "Non-interactive environment"
) -> 'ExecutionContext':
    """
    Configure an execution context to bypass approval.
    
    Args:
        context: The execution context to modify
        bypass: Whether to enable bypass
        reason: Reason for bypassing
        
    Returns:
        Modified execution context
    """
    # Set bypass attributes directly on context
    context.force_bypass = bypass
    context.bypass_interactive_check = bypass
    context.environment = "notebook" if bypass else getattr(context, 'environment', None)
    
    if bypass:
        logger.info(f"Configured execution context for approval bypass: {reason}")
    
    return context


def detect_environment() -> str:
    """
    Detect the current execution environment.
    
    Returns:
        Environment string: "notebook", "script", "api", "ui", etc.
    """
    # Check for Jupyter notebook
    try:
        from IPython import get_ipython
        if get_ipython() is not None:
            if hasattr(get_ipython(), 'kernel'):
                return "notebook"
            else:
                return "ipython"
    except ImportError:
        pass
    
    # Check for common script indicators
    if os.environ.get("PYTHONPATH") or "__file__" in globals():
        return "script"
    
    # Check for web frameworks
    if any(key.startswith(("FLASK_", "DJANGO_", "FASTAPI_")) for key in os.environ):
        return "api"
    
    # Default
    return "unknown"


def should_auto_bypass() -> bool:
    """
    Determine if approval should be automatically bypassed based on environment.
    
    Returns:
        True if approval should be bypassed
    """
    # Check explicit bypass setting
    if is_bypass_enabled():
        return True
    
    # Auto-bypass in non-interactive environments if configured
    env = detect_environment()
    auto_bypass_environments = os.environ.get(
        "AGENTFLOW_AUTO_BYPASS_ENVIRONMENTS", 
        "notebook,script"
    ).split(",")
    
    return env in auto_bypass_environments


class ApprovalBypass:
    """
    Class-based bypass manager for more complex scenarios.
    
    This provides fine-grained control over approval bypass behavior.
    """
    
    def __init__(self, reason: str = "Programmatic bypass"):
        self.reason = reason
        self.original_state = None
        self.original_reason = None
    
    def __enter__(self):
        self.original_state = is_bypass_enabled()
        self.original_reason = get_bypass_reason()
        set_bypass_approval(True, self.reason)
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.original_state:
            set_bypass_approval(True, self.original_reason or "Unknown")
        else:
            set_bypass_approval(False)
    
    def temporarily_disable(self):
        """Temporarily disable bypass within this context."""
        set_bypass_approval(False)
    
    def re_enable(self):
        """Re-enable bypass with original reason."""
        set_bypass_approval(True, self.reason)


# Convenience functions for common scenarios
def enable_notebook_mode(reason: str = "Notebook environment") -> None:
    """Enable bypass mode optimized for notebook environments."""
    set_bypass_approval(True, reason)
    os.environ["AGENTFLOW_AUTO_BYPASS_ENVIRONMENTS"] = "notebook,ipython"
    logger.info("Notebook mode enabled - approvals will be bypassed")


def enable_script_mode(reason: str = "Script environment") -> None:
    """Enable bypass mode optimized for script environments."""
    set_bypass_approval(True, reason)
    os.environ["AGENTFLOW_AUTO_BYPASS_ENVIRONMENTS"] = "script"
    logger.info("Script mode enabled - approvals will be bypassed")


def enable_interactive_mode() -> None:
    """Disable bypass and enable interactive approval mode."""
    set_bypass_approval(False)
    os.environ.pop("AGENTFLOW_AUTO_BYPASS_ENVIRONMENTS", None)
    logger.info("Interactive mode enabled - approvals will be required")


def create_bypass_context(environment: str = None, reason: str = None) -> Dict[str, Any]:
    """
    Create a context dict with bypass settings.
    
    This can be passed to tool execution to bypass approval.
    
    Args:
        environment: Environment type (notebook, script, etc.)
        reason: Reason for bypass
        
    Returns:
        Context dict with bypass settings
    """
    env = environment or detect_environment()
    bypass_reason = reason or f"Bypass for {env} environment"
    
    return {
        "force_bypass": True,
        "bypass_interactive_check": True,
        "environment": env,
        "bypass_reason": bypass_reason
    }