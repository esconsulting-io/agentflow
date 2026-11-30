"""Frozen0131 prompt validation contract; runtime prompt policy must not alter historical migration behavior."""

from jinja2 import StrictUndefined, meta, nodes
from jinja2.exceptions import TemplateError
from jinja2.sandbox import SandboxedEnvironment


class PromptBlockContractError(ValueError):
    """Frozen migration validation failure."""


_VARIABLES = frozenset({"agent_name", "tenant_name", "user_id", "client_timezone", "user_name", "user_email"})
_ALLOWED_NODE_TYPES = (nodes.Template, nodes.Output, nodes.TemplateData, nodes.Name, nodes.Const)
_MAX_TEMPLATE_SOURCE_CHARS = 32768
_ENVIRONMENT = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
_ENVIRONMENT.filters.clear()
_ENVIRONMENT.globals.clear()
_ENVIRONMENT.tests.clear()


def validate_user_prompt_template(source: str) -> set[str]:
    if not isinstance(source, str) or not source.strip():
        raise PromptBlockContractError("Prompt template body must be a non-blank string")
    if len(source) > _MAX_TEMPLATE_SOURCE_CHARS:
        raise PromptBlockContractError(f"Prompt template body exceeds {_MAX_TEMPLATE_SOURCE_CHARS} characters")
    try:
        parsed = _ENVIRONMENT.parse(source)
    except TemplateError as exc:
        raise PromptBlockContractError(f"Invalid prompt template: {exc}") from exc
    for node in parsed.find_all(nodes.Node):
        if not isinstance(node, _ALLOWED_NODE_TYPES):
            raise PromptBlockContractError(f"Prompt templates cannot use {type(node).__name__}")
    variables = meta.find_undeclared_variables(parsed)
    unavailable = sorted(variables - _VARIABLES)
    if unavailable:
        raise PromptBlockContractError(f"Unknown prompt template variables: {unavailable}")
    return variables
