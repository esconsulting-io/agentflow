"""Workspace argument locks: a tenant pins an argument of a code-defined tool to one fixed value.

A lock lives in ``tools.configuration["locked_arguments"]`` as ``{argument name: value}``. A locked argument is
absent from the schema the model sees, refused when a caller supplies it, and filled in before the call is
validated, so the tool function receives it like any other argument.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from framework.exceptions import ToolValidationError
from framework.llm.model_registry import ReasoningEffortValue, validate_json_schema_model_id
from framework.llm.reasoning import background_reasoning_for_model

if TYPE_CHECKING:
    from framework.tools.tool import Tool

LOCKED_ARGUMENTS_KEY = "locked_arguments"
# Framework-owned call fields; a workspace never fixes them.
UNLOCKABLE_ARGUMENT_NAMES: frozenset[str] = frozenset({"blocking", "runtime"})

LockableArgumentKind = Literal["chat_model", "enum"]


class LockableArgument(BaseModel):
    """An argument the settings UI offers a lock control for, with the value an omitted argument resolves to."""

    name: str
    kind: LockableArgumentKind
    options: list[str] | None
    nullable: bool
    resolved_default: str | None


def _lockable_fields(tool: Tool) -> dict[str, FieldInfo]:
    """The argument fields of a code-defined tool; any other tool has no lockable arguments."""
    if not getattr(tool, "strict_runtime_contract", False):
        raise ValueError(f"Tool '{tool.name}' is not a code-defined tool; its arguments cannot be locked")
    return {} if tool.args_schema is None else dict(tool.args_schema.model_fields)


def _field_type(field: FieldInfo) -> Any:
    return Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation


def validate_locked_arguments(tool: Tool, locked_arguments: object) -> dict[str, Any]:
    """Return ``locked_arguments`` as the values the tool's own argument types accept.

    Raises:
        ValueError: The map is not an object, the tool is not code-defined, a name is reserved or unknown, or a
            value does not validate against its argument's type.
    """
    if not isinstance(locked_arguments, Mapping) or any(not isinstance(name, str) for name in locked_arguments):
        raise ValueError("locked_arguments must be an object keyed by argument name")
    fields = _lockable_fields(tool)
    validated: dict[str, Any] = {}
    for name, value in locked_arguments.items():
        if name in UNLOCKABLE_ARGUMENT_NAMES:
            raise ValueError(f"Argument '{name}' of tool '{tool.name}' is reserved and cannot be locked")
        field = fields.get(name)
        if field is None:
            raise ValueError(f"Tool '{tool.name}' has no argument '{name}'; lockable arguments: {sorted(fields)}")
        adapter = TypeAdapter(_field_type(field))
        try:
            validated[name] = adapter.dump_python(adapter.validate_python(value), mode="json")
        except ValidationError as exc:
            reasons = "; ".join(error["msg"] for error in exc.errors())
            raise ValueError(f"Locked value for argument '{name}' of tool '{tool.name}' is invalid: {reasons}") from exc
    return validated


def configured_locked_arguments(tool: Tool, configuration: Mapping[str, Any]) -> dict[str, Any]:
    """The validated locks a tool row's ``configuration`` carries; empty when it carries none."""
    locked_arguments = configuration.get(LOCKED_ARGUMENTS_KEY, {})
    if not isinstance(locked_arguments, Mapping):
        raise ValueError("tools.configuration.locked_arguments must be an object")
    return validate_locked_arguments(tool, locked_arguments) if locked_arguments else {}


def apply_locked_arguments(
    tool_name: str, arguments: dict[str, Any], locked_arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Return ``arguments`` with every locked value filled in; a caller-supplied locked argument is refused."""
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
    return {**arguments, **locked_arguments}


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
    """The effort a background call on ``model`` runs with; ``None`` when the model carries no reasoning control."""
    if model is None:
        return None
    reasoning = background_reasoning_for_model(model)
    if reasoning.mode == "effort":
        return reasoning.effort
    return "none" if reasoning.mode == "disabled" else None


def lockable_arguments(
    tool: Tool, locked_arguments: Mapping[str, Any], default_model: str | None
) -> list[LockableArgument]:
    """The optional chat-model and string-choice arguments of ``tool``, classified by their types.

    ``default_model`` is the chat model an omitted model argument resolves to for this tenant. An omitted
    reasoning-effort argument resolves to the background effort of the model that runs: the locked model when the
    tool's model argument is locked to an id, else ``default_model``.
    """
    if not getattr(tool, "strict_runtime_contract", False) or tool.args_schema is None:
        return []
    typed = {
        name: _value_type(field)
        for name, field in tool.args_schema.model_fields.items()
        if not field.is_required() and name not in UNLOCKABLE_ARGUMENT_NAMES
    }
    running_model = default_model
    for name, (bare, metadata, _nullable) in typed.items():
        if _is_json_schema_model_id(bare, metadata) and isinstance(locked_arguments.get(name), str):
            running_model = locked_arguments[name]
    described: list[LockableArgument] = []
    for name, (bare, metadata, nullable) in typed.items():
        if _is_json_schema_model_id(bare, metadata):
            described.append(
                LockableArgument(
                    name=name, kind="chat_model", options=None, nullable=nullable, resolved_default=default_model
                )
            )
            continue
        options = _string_options(bare)
        if options is None:
            continue
        default = tool.args_schema.model_fields[name].default
        if isinstance(default, Enum):
            default = default.value
        if not isinstance(default, str):
            default = _background_effort(running_model) if bare == ReasoningEffortValue else None
        described.append(
            LockableArgument(name=name, kind="enum", options=options, nullable=nullable, resolved_default=default)
        )
    return described
