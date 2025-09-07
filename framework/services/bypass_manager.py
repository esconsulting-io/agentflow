"""
Centralized Bypass Manager

Handles all approval bypass logic in a centralized, configurable way.
Includes smart environment detection and clear bypass reasoning.
"""

import os
import sys
import inspect
from typing import Optional, Dict, Any, List
from dataclasses import dataclass

from ..models.approval_models import (
    BypassContext, EnvironmentType, ApprovalRequest, RiskLevel
)
from ..logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class BypassRule:
    """A rule for determining when to bypass approval."""
    
    name: str
    condition: callable
    reason: str
    priority: int = 100  # Lower numbers = higher priority
    

class BypassManager:
    """
    Centralized manager for approval bypass logic.
    
    Handles environment detection, bypass rules, and provides clear
    reasoning for bypass decisions.
    """
    
    def __init__(self):
        self._rules: List[BypassRule] = []
        self._context_cache: Optional[BypassContext] = None
        self._setup_default_rules()
        
    def _setup_default_rules(self):
        """Set up default bypass rules in priority order."""
        
        # Rule 1: Explicit environment variable (highest priority)
        self.add_rule(
            name="env_bypass",
            condition=lambda ctx, req: os.getenv("AGENTFLOW_BYPASS_APPROVAL", "").lower() == "true",
            reason="Bypassed via AGENTFLOW_BYPASS_APPROVAL environment variable",
            priority=1
        )
        
        # Rule 2: Test mode bypass
        self.add_rule(
            name="test_mode", 
            condition=lambda ctx, req: ctx.test_mode or ctx.environment == EnvironmentType.TEST,
            reason="Bypassed in test mode",
            priority=2
        )
        
        # Rule 3: Force bypass flag
        self.add_rule(
            name="force_bypass",
            condition=lambda ctx, req: ctx.force_bypass,
            reason="Force bypass flag enabled",
            priority=3
        )
        
        # Rule 4: Low risk + notebook environment
        self.add_rule(
            name="low_risk_notebook",
            condition=lambda ctx, req: (
                req.risk_level == RiskLevel.LOW and 
                ctx.environment == EnvironmentType.NOTEBOOK and
                not ctx.interactive_session
            ),
            reason="Low risk operation in non-interactive notebook",
            priority=10
        )
        
        # Rule 5: Script execution
        self.add_rule(
            name="script_execution",
            condition=lambda ctx, req: (
                ctx.environment == EnvironmentType.SCRIPT and
                not ctx.interactive_session and
                req.risk_level != RiskLevel.HIGH
            ),
            reason="Non-interactive script execution (not high risk)",
            priority=15
        )
        
        # Rule 6: Auto-bypass for successful tools (if configured)
        self.add_rule(
            name="auto_bypass_success",
            condition=lambda ctx, req: req.auto_bypass_internal,
            reason="Auto-bypass enabled for this tool based on success history",
            priority=20
        )
        
    def add_rule(self, name: str, condition: callable, reason: str, priority: int = 100):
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
        
    def remove_rule(self, name: str) -> bool:
        """Remove a bypass rule by name."""
        for i, rule in enumerate(self._rules):
            if rule.name == name:
                self._rules.pop(i)
                logger.debug(f"Removed bypass rule '{name}'")
                return True
        return False
        
    def get_bypass_context(self) -> BypassContext:
        """
        Get the current bypass context, with caching for performance.
        """
        if self._context_cache is None:
            self._context_cache = self._detect_environment()
        return self._context_cache
        
    def clear_context_cache(self):
        """Clear the context cache to force re-detection."""
        self._context_cache = None
        
    def should_bypass_approval(self, request: ApprovalRequest) -> tuple[bool, Optional[str]]:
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
            return True, request.bypass_reason_internal or "Request pre-marked as bypassed"
            
        # Evaluate rules in priority order
        for rule in self._rules:
            try:
                if rule.condition(context, request):
                    logger.info(f"Approval bypass triggered by rule '{rule.name}': {rule.reason}")
                    return True, rule.reason
            except Exception as e:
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
        if 'pytest' in sys.modules or os.getenv('PYTEST_CURRENT_TEST'):
            return True
            
        # Check for unittest  
        if 'unittest' in sys.modules:
            return True
            
        # Check command line
        if 'pytest' in sys.argv[0] or 'python -m pytest' in ' '.join(sys.argv):
            return True
            
        # Check for test-specific environment variables
        test_vars = ['CI', 'TESTING', 'PYTEST_CURRENT_TEST', 'UNIT_TEST']
        if any(os.getenv(var) for var in test_vars):
            return True
            
        return False
        
    def _is_jupyter_environment(self) -> bool:
        """Detect if running in Jupyter notebook/lab."""
        try:
            # Check for IPython kernel
            if 'ipykernel' in sys.modules:
                return True
                
            # Check for Jupyter runtime directory
            if os.getenv('JUPYTER_RUNTIME_DIR') or os.getenv('JUPYTER_DATA_DIR'):
                return True
                
            # Check for IPython session
            try:
                from IPython import get_ipython
                if get_ipython() is not None:
                    return True
            except ImportError:
                pass
                
        except Exception:
            pass
            
        return False
        
    def _is_interactive_jupyter(self) -> bool:
        """Check if Jupyter session is interactive."""
        try:
            from IPython import get_ipython
            ipython = get_ipython()
            if ipython is None:
                return False
                
            # Check if we're in a kernel with active execution
            if hasattr(ipython, 'kernel'):
                return True
                
            # Check for active input/output  
            if hasattr(ipython, 'execution_count') and ipython.execution_count > 0:
                return True
                
        except Exception:
            pass
            
        return False
        
    def _is_script_environment(self) -> bool:
        """Detect if running as a standalone script."""
        # Strict detection to avoid misclassifying API/servers as scripts
        try:
            # Explicit main-module run
            if __name__ == '__main__':
                return True
            
            # Invoked via a .py entrypoint
            if sys.argv and sys.argv[0].endswith('.py'):
                return True
            
            # Common server launchers should NOT be treated as scripts
            argv0 = (sys.argv[0] if sys.argv else '').lower()
            if any(x in argv0 for x in ('uvicorn', 'gunicorn', 'uvicorn.workers', 'hypercorn')):
                return False
        except Exception:
            pass
        
        # Default: not a script (treat as API/UI unless explicitly detected)
        return False
        
    def get_environment_info(self) -> Dict[str, Any]:
        """Get detailed environment information for debugging."""
        context = self.get_bypass_context()
        
        return {
            "environment": context.environment.value,
            "interactive_session": context.interactive_session,
            "force_bypass": context.force_bypass,
            "test_mode": context.test_mode,
            "python_executable": sys.executable,
            "argv": sys.argv,
            "modules": list(sys.modules.keys())[:10],  # First 10 for brevity
            "environment_variables": {
                k: v for k, v in os.environ.items() 
                if k.startswith(('AGENTFLOW_', 'JUPYTER_', 'PYTEST_', 'CI'))
            }
        }
        
    def validate_bypass_request(self, request: ApprovalRequest) -> bool:
        """
        Validate that a bypass request is legitimate.
        
        Can be used to prevent malicious bypass attempts.
        """
        # Basic validation - can be extended
        if request.bypass_reason_internal and not request.bypass_source_internal:
            logger.warning(f"Bypass request for {request.tool_name} missing source")
            return False
            
        return True


# Global bypass manager instance
_bypass_manager: Optional[BypassManager] = None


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


def enable_notebook_bypass(reason: str = "Interactive notebook session"):
    """Convenience function to enable bypass for notebook environments."""
    manager = get_bypass_manager()
    context = manager.get_bypass_context()
    
    if context.environment == EnvironmentType.NOTEBOOK:
        context.force_bypass = True
        manager._context_cache = context
        logger.info(f"Notebook bypass enabled: {reason}")
    else:
        logger.warning("enable_notebook_bypass() called outside notebook environment")


def disable_all_bypasses():
    """Disable all bypass mechanisms (for production environments)."""
    manager = get_bypass_manager()
    manager._rules.clear()  # Remove all rules
    context = manager.get_bypass_context()
    context.force_bypass = False
    context.test_mode = False
    logger.warning("All approval bypasses have been disabled")
