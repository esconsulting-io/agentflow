# path: agentflow_core/extensions/api/llm.py
"""The public extension API re-exports what extensions may import."""

from agentflow_core.llm.tenant_resolution import resolve_task_model as resolve_task_model

__all__ = ["resolve_task_model"]
