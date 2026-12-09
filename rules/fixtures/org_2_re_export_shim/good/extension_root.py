# path: framework/extensions/api/llm.py
"""The public extension API re-exports what extensions may import."""

from framework.services.tenant_llm_service import resolve_task_model as resolve_task_model

__all__ = ["resolve_task_model"]
