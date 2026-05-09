"""Render strategy for the prompt-data pipeline.

Templates are rendered with Jinja2 (already a project dependency, used by
``framework/services/brand_template_renderer.py``). The pipeline accepts
either a string template (Jinja2 syntax: ``{{ var }}``, ``{% if %}``, etc.)
or a callable that receives the fetched ``SimpleNamespace`` and returns the
rendered body.

A single shared ``SandboxedEnvironment`` is reused across calls to avoid the
per-call construction cost. Templates are parsed on every render — Jinja2's
template cache only applies to ``Environment.get_template`` with a Loader,
not to ``from_string``.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

_ENV = SandboxedEnvironment(
    autoescape=False,
    keep_trailing_newline=False,
    undefined=StrictUndefined,
)


def render_body(template: str | Callable[[SimpleNamespace], str], data: SimpleNamespace) -> str:
    """Render the pipeline body from a string template or a callable."""
    rendered = template(data) if callable(template) else _ENV.from_string(template).render(**vars(data))
    if not isinstance(rendered, str):
        raise TypeError(f"render returned {type(rendered).__name__}; expected str")
    return rendered.rstrip()


__all__ = ["render_body"]
