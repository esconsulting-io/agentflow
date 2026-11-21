"""Arguments the framework fills into a tool call: workspace locks, system-value bindings and resolved defaults.

Who fills a tool argument is a per-tool, per-argument workspace setting; argument names carry no meaning. An
argument is filled by the agent (the default), fixed to a literal value (``tools.configuration["locked_arguments"]``,
``{argument: value}``), or bound to a system value (``tools.configuration["bound_arguments"]``,
``{argument: system value name}``, see :mod:`framework.tools.system_values`). Both settings apply to every tool kind
(code-defined, JavaScript and customer toolkit, custom API and MCP).

A fixed or bound argument is absent from the schema the agent sees, refused when a caller supplies it, and filled in
before the call is validated, so the tool receives it like any other argument. In memory one map carries both: the
*locked arguments* of a tool are its fixed values plus a :class:`SystemValueBinding` for each bound argument, which
the call resolves from its own runtime context. A model or reasoning-effort argument that the call and the locks
leave unset is filled the same way with the value it runs with, so the tool receives, and a person reading the call's
input sees, the concrete model. A person reading the call's input sees a bound argument as its system value's
label, never its value.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel

from framework.exceptions import ToolError, ToolValidationError
from framework.llm.model_registry import ReasoningEffortValue, validate_json_schema_model_id
from framework.llm.reasoning import ReasoningNotSupportedError, background_reasoning_for_model
from framework.tools.system_values import SystemValue, get_system_value, resolve_system_value

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo

    from framework.tools.runtime_context import ToolRuntimeContext
    from framework.tools.tool import Tool

LOCKED_ARGUMENTS_KEY = "locked_arguments"
BOUND_ARGUMENTS_KEY = "bound_arguments"
# ``extra_metadata`` key of a tool call's request row: the argument values the framework filled into that call
# (applied locks, the label of each bound system value, and resolved model and reasoning-effort defaults), as they
# were when it ran.
FILLED_ARGUMENTS_KEY = "filled_arguments"
# Framework-owned call fields; a workspace never fixes or binds them.
UNLOCKABLE_ARGUMENT_NAMES: frozenset[str] = frozenset({"blocking", "runtime"})

LockableArgumentKind = Literal["chat_model", "enum"]


@dataclass(frozen=True, slots=True)
class SystemValueBinding:
    """A locked argument the call fills from its runtime context with ``value``."""

    value: SystemValue


class LockableArgument(BaseModel):
    """An argument the settings UI offers a lock control for, with the value an omitted argument resolves to."""

    name: str
    kind: LockableArgumentKind
    options: list[str] | None
    nullable: bool
    resolved_default: str | None


def _field_type(field: FieldInfo) -> Any:
    return Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation


def _settable_argument_names(tool: Tool) -> list[str]:
    """The arguments of ``tool`` a workspace may fix or bind: every argument its agent-facing schema declares."""
    return sorted(set(tool.parameters_schema_without(frozenset())["properties"]) - UNLOCKABLE_ARGUMENT_NAMES)


def _require_settable(tool: Tool, name: str, setting: str) -> None:
    if name in UNLOCKABLE_ARGUMENT_NAMES:
        raise ValueError(f"Argument '{name}' of tool '{tool.name}' is reserved and cannot be {setting}")
    settable = _settable_argument_names(tool)
    if name not in settable:
        raise ValueError(f"Tool '{tool.name}' has no argument '{name}'; arguments: {settable}")


def validate_locked_arguments(tool: Tool, locked_arguments: object) -> dict[str, Any]:
    """Return ``locked_arguments`` as the values the tool's own argument validation accepts.

    Raises:
        ValueError: The map is not an object, a name is reserved or unknown, or a value does not validate against
            its argument's schema.
    """
    if not isinstance(locked_arguments, Mapping) or any(not isinstance(name, str) for name in locked_arguments):
        raise ValueError("locked_arguments must be an object keyed by argument name")
    validated: dict[str, Any] = {}
    for name, value in locked_arguments.items():
        _require_settable(tool, name, "locked")
        try:
            validated[name] = tool.validate_argument_value(name, value)
        except ValueError as exc:
            raise ValueError(f"Locked value for argument '{name}' of tool '{tool.name}' is invalid: {exc}") from exc
    return validated


def _resolved_reference(schema: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any]:
    reference = schema.get("$ref")
    if not isinstance(reference, str):
        return schema
    for prefix in ("#/$defs/", "#/definitions/"):
        definitions = root.get(prefix[2:-1])
        if reference.startswith(prefix) and isinstance(definitions, Mapping):
            target = definitions.get(reference.removeprefix(prefix))
            if isinstance(target, Mapping):
                return _resolved_reference(target, root)
    raise ValueError(f"schema reference {reference!r} does not resolve inside the tool's schema")


# String constraints a system value's run-time value cannot be guaranteed to meet: the value differs per call.
_UNGUARANTEED_STRING_CONSTRAINTS = ("const", "enum", "pattern", "maxLength", "contentEncoding", "contentMediaType")


def _binding_refusal(schema: Mapping[str, Any], root: Mapping[str, Any], value: SystemValue) -> str | None:
    """Why an argument ``schema`` cannot take every value ``value`` fills in; ``None`` when it can.

    The schema must declare the value's JSON type (alone, in a type list, or in a union member) and place no
    constraint the value cannot be guaranteed to meet: a fixed set of values, a pattern, a maximum length, or a
    format other than the value's own.
    """
    schema = _resolved_reference(schema, root)
    for union in ("anyOf", "oneOf"):
        members = schema.get(union)
        if isinstance(members, list):
            reasons = [
                _binding_refusal(member, root, value) if isinstance(member, Mapping) else "is not a schema"
                for member in members
            ]
            return None if any(reason is None for reason in reasons) else next(r for r in reasons if r is not None)
    if isinstance(schema.get("allOf"), list):
        for member in schema["allOf"]:
            reason = _binding_refusal(member, root, value) if isinstance(member, Mapping) else "is not a schema"
            if reason is not None:
                return reason
    declared = schema.get("type")
    if declared is not None and value.json_type not in (declared if isinstance(declared, list) else [declared]):
        return f"does not accept {value.json_type} values"
    for constraint in _UNGUARANTEED_STRING_CONSTRAINTS:
        if constraint in schema:
            return f"declares '{constraint}', which the {value.label.lower()} is not guaranteed to meet"
    declared_format = schema.get("format")
    if declared_format is not None and declared_format != value.json_format:
        return f"declares format '{declared_format}', which the {value.label.lower()} is not guaranteed to meet"
    return None


def validate_bound_arguments(
    tool: Tool, bound_arguments: object, *, locked_arguments: Mapping[str, Any]
) -> dict[str, str]:
    """Return ``bound_arguments`` after checking each binding against the tool's own argument validation.

    Each argument's schema must admit every value its system value fills in (:func:`_binding_refusal`), and the
    argument's full validation (type, format, length and model constraints) must accept the system value's
    representative example.

    Raises:
        ValueError: The map is not an object of system value names, a name is reserved or unknown, an argument is
            also fixed by ``locked_arguments``, or its schema or validation does not take the system value.
    """
    if not isinstance(bound_arguments, Mapping) or any(not isinstance(name, str) for name in bound_arguments):
        raise ValueError("bound_arguments must be an object keyed by argument name")
    schema = tool.parameters_schema_without(frozenset())
    validated: dict[str, str] = {}
    for name, system_value_name in bound_arguments.items():
        _require_settable(tool, name, "bound")
        if name in locked_arguments:
            raise ValueError(
                f"Argument '{name}' of tool '{tool.name}' cannot be both fixed to a value and bound to a system value"
            )
        value = get_system_value(system_value_name)
        reason = _binding_refusal(schema["properties"][name], schema, value)
        if reason is None:
            try:
                tool.validate_argument_value(name, value.example)
            except ValueError as exc:
                reason = f"refuses a value like {value.example!r}: {exc}"
        if reason is not None:
            raise ValueError(
                f"Argument '{name}' of tool '{tool.name}' cannot be bound to the {value.label.lower()}: it {reason}"
            )
        validated[name] = value.name
    return validated


def configured_locked_arguments(tool: Tool, configuration: Mapping[str, Any]) -> dict[str, Any]:
    """The locked arguments a tool row's ``configuration`` carries: each fixed value and a
    :class:`SystemValueBinding` for each bound argument; empty when it carries neither."""
    locked_arguments = configuration.get(LOCKED_ARGUMENTS_KEY, {})
    bound_arguments = configuration.get(BOUND_ARGUMENTS_KEY, {})
    if not isinstance(locked_arguments, Mapping):
        raise ValueError("tools.configuration.locked_arguments must be an object")
    if not isinstance(bound_arguments, Mapping):
        raise ValueError("tools.configuration.bound_arguments must be an object")
    fixed = validate_locked_arguments(tool, locked_arguments) if locked_arguments else {}
    bound = validate_bound_arguments(tool, bound_arguments, locked_arguments=fixed) if bound_arguments else {}
    return {**fixed, **{name: SystemValueBinding(get_system_value(value)) for name, value in bound.items()}}


def apply_locked_arguments(
    tool_name: str,
    arguments: dict[str, Any],
    locked_arguments: Mapping[str, Any],
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Return ``arguments`` with every locked argument filled in: a fixed value as it is, a bound system value as
    ``runtime`` resolves it. A caller-supplied locked argument is refused, and so is a bound system value the call
    does not carry."""
    supplied = sorted(locked_arguments.keys() & arguments.keys())
    if supplied:
        names = ", ".join(f"'{name}'" for name in supplied)
        raise ToolValidationError(
            message=(
                f"Tool '{tool_name}' does not accept {names}: a workspace admin fixed "
                f"{'this argument' if len(supplied) == 1 else 'these arguments'}. Call the tool again without "
                f"{'it' if len(supplied) == 1 else 'them'}."
            ),
            tool_name=tool_name,
            details={"locked_arguments": supplied},
        )
    return {
        **arguments,
        **{
            name: (
                resolve_system_value(tool_name, name, value.value, runtime)
                if isinstance(value, SystemValueBinding)
                else value
            )
            for name, value in locked_arguments.items()
        },
    }


def shown_locked_arguments(locked_arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The locked arguments as a person reading a call sees them: each fixed value, and each bound system value's
    label in place of its value."""
    return {
        name: value.value.label if isinstance(value, SystemValueBinding) else value
        for name, value in locked_arguments.items()
    }


def conceal_bound_values(error: ToolError, locked_arguments: Mapping[str, Any], runtime: ToolRuntimeContext) -> None:
    """Replace every bound system value a tool error carries (its inputs, details and message) with the value's
    label, so an error a model or person reads never shows what the run filled in."""
    bound = {name: value.value for name, value in locked_arguments.items() if isinstance(value, SystemValueBinding)}
    if not bound:
        return
    replacements = {
        resolved: value.label for value in bound.values() if (resolved := value.resolve(runtime)) is not None
    }

    def conceal(item: Any) -> Any:
        if isinstance(item, str):
            for resolved, label in replacements.items():
                item = item.replace(resolved, label)
            return item
        if isinstance(item, Mapping):
            return {key: conceal(child) for key, child in item.items()}
        if isinstance(item, list | tuple):
            return [conceal(child) for child in item]
        return item

    error.inputs = {
        name: bound[name].label if name in bound else conceal(child) for name, child in error.inputs.items()
    }
    error.details = conceal(error.details)
    error.message = conceal(error.message)


def _unwrapped(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    """An annotation's bare type and the ``Annotated`` metadata around it."""
    if get_origin(annotation) is Annotated:
        inner, *metadata = get_args(annotation)
        bare, inner_metadata = _unwrapped(inner)
        return bare, (*inner_metadata, *metadata)
    return annotation, ()


def _value_type(field: FieldInfo) -> tuple[Any, tuple[Any, ...], bool]:
    """The argument's single non-null type, its metadata, and whether the argument also accepts ``None``.

    The type is ``None`` for a union of several non-null types.
    """
    bare, metadata = _unwrapped(_field_type(field))
    if get_origin(bare) not in {Union, UnionType}:
        return bare, metadata, bare is NoneType
    members = [member for member in get_args(bare) if member is not NoneType]
    nullable = len(members) != len(get_args(bare))
    if len(members) != 1:
        return None, (), nullable
    bare, member_metadata = _unwrapped(members[0])
    return bare, (*member_metadata, *metadata), nullable


def _is_json_schema_model_id(bare: Any, metadata: tuple[Any, ...]) -> bool:
    return bare is str and any(
        isinstance(item, AfterValidator) and item.func is validate_json_schema_model_id for item in metadata
    )


def _string_options(bare: Any) -> list[str] | None:
    """The values of a ``Literal`` or ``Enum`` of strings; ``None`` for any other type."""
    if get_origin(bare) is Literal:
        values = list(get_args(bare))
    elif isinstance(bare, type) and issubclass(bare, Enum):
        values = [member.value for member in bare]
    else:
        return None
    return values if values and all(isinstance(value, str) for value in values) else None


def _background_effort(model: str | None) -> str | None:
    """The effort a background call on ``model`` runs with, as an argument value; ``None`` when the model carries
    no reasoning control an argument could state."""
    if model is None:
        return None
    try:
        reasoning = background_reasoning_for_model(model)
    except ReasoningNotSupportedError:
        return None
    if reasoning.mode == "effort":
        return reasoning.effort
    return "none" if reasoning.mode == "disabled" else None


def _optional_arguments(tool: Tool) -> dict[str, tuple[Any, tuple[Any, ...], bool]]:
    """The type of each optional argument of a code-defined tool, which classifies its model, reasoning-effort and
    choice arguments."""
    if not getattr(tool, "strict_runtime_contract", False) or tool.args_schema is None:
        return {}
    return {
        name: _value_type(field)
        for name, field in tool.args_schema.model_fields.items()
        if not field.is_required() and name not in UNLOCKABLE_ARGUMENT_NAMES
    }


async def resolve_default_model(
    tenant_id: str | None, *, principal: Any | None = None, policy: Any | None = None
) -> str | None:
    """The chat model an unset model argument runs on: the tenant's waterfall model that produces strict JSON
    Schema, resolved as dispatch resolves it (policy, runtime scope and provider entitlement). ``None`` when no
    model resolves. ``policy`` is the tenant model policy when the caller has already loaded it."""
    from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_model

    try:
        resolved = await resolve_tenant_model(
            tenant_id,
            None,
            task="a tool's default model",
            principal=principal,
            require_json_schema=True,
            effective_policy=policy,
        )
    except TenantModelPolicyError:
        return None
    return resolved.model


def argument_defaults(tool: Tool, values: Mapping[str, Any], default_model: str | None) -> dict[str, str | None]:
    """The value each model and reasoning-effort argument of ``tool`` runs with when it is unset.

    ``values`` are the arguments already decided (supplied or locked) and ``default_model`` is
    :func:`resolve_default_model` for the tenant. A model argument defaults to ``default_model``. A reasoning-effort
    argument defaults to the background effort of the model that runs: the model argument's value when it has one,
    else ``default_model``; it has no default when that model carries no reasoning control.
    """
    typed = _optional_arguments(tool)
    running_model = default_model
    for name, (bare, metadata, _nullable) in typed.items():
        if _is_json_schema_model_id(bare, metadata) and isinstance(values.get(name), str):
            running_model = values[name]
    defaults: dict[str, str | None] = {}
    for name, (bare, metadata, _nullable) in typed.items():
        if _is_json_schema_model_id(bare, metadata):
            defaults[name] = default_model
        elif bare == ReasoningEffortValue:
            defaults[name] = _background_effort(running_model)
    return defaults


async def framework_filled_arguments(
    tool: Tool, arguments: Mapping[str, Any], locked_arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """The argument values the framework fills into one call of ``tool``.

    Every fixed value, the label of every bound system value (the value itself is resolved when the call runs and
    is never recorded), plus the resolved default of each model and reasoning-effort argument that the call and the
    locks leave unset, so the tool receives the concrete model it runs on. Empty for a call that supplies a locked
    argument, which is refused before it runs.
    """
    from framework.context.tool_context import get_tenant_id

    if locked_arguments.keys() & arguments.keys():
        return {}
    filled = shown_locked_arguments(locked_arguments)
    decided = {**arguments, **locked_arguments}
    typed = _optional_arguments(tool)
    unset = [
        name
        for name, (bare, metadata, _nullable) in typed.items()
        if decided.get(name) is None and (_is_json_schema_model_id(bare, metadata) or bare == ReasoningEffortValue)
    ]
    if not unset:
        return filled
    needs_default_model = any(
        _is_json_schema_model_id(bare, metadata) and not isinstance(decided.get(name), str)
        for name, (bare, metadata, _nullable) in typed.items()
    )
    default_model = await resolve_default_model(get_tenant_id()) if needs_default_model else None
    defaults = argument_defaults(tool, decided, default_model)
    filled.update({name: defaults[name] for name in unset if defaults[name] is not None})
    return filled


def lockable_arguments(
    tool: Tool, locked_arguments: Mapping[str, Any], default_model: str | None
) -> list[LockableArgument]:
    """The optional chat-model and string-choice arguments of ``tool``, classified by their types.

    ``resolved_default`` is the value a run fills in for an unset argument (:func:`argument_defaults` with the
    workspace's locks), or a choice argument's own declared default.
    """
    defaults = argument_defaults(tool, locked_arguments, default_model)
    described: list[LockableArgument] = []
    for name, (bare, metadata, nullable) in _optional_arguments(tool).items():
        if _is_json_schema_model_id(bare, metadata):
            described.append(
                LockableArgument(
                    name=name, kind="chat_model", options=None, nullable=nullable, resolved_default=defaults[name]
                )
            )
            continue
        options = _string_options(bare)
        if options is None:
            continue
        default = tool.args_schema.model_fields[name].default if tool.args_schema is not None else None
        if isinstance(default, Enum):
            default = default.value
        if not isinstance(default, str):
            default = defaults.get(name)
        described.append(
            LockableArgument(name=name, kind="enum", options=options, nullable=nullable, resolved_default=default)
        )
    return described
