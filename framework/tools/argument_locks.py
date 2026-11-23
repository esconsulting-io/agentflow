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
leave unset is filled the same way with the value it runs with, and so is a council-models argument
(:class:`~framework.llm.council_models.WorkspaceDefaultCouncilModels`) with the workspace default council models it
seats, so the tool receives, and a person reading the call's input sees, the concrete models. A model argument's type
names its kind: a chat model (``JsonSchemaModelArgument``) defaults to the workspace's default chat model, an
image-generation model (``ImageGenerationModelId``) to the workspace's default image model. A person reading the
call's input sees a bound argument as its system value's label, never its value.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel

from framework.exceptions import ToolError, ToolValidationError
from framework.llm.council_models import WorkspaceDefaultCouncilModels
from framework.llm.model_registry import (
    ReasoningEffortValue,
    validate_image_generation_model_id,
    validate_json_schema_model_id,
)
from framework.llm.reasoning import ReasoningNotSupportedError, background_reasoning_for_model
from framework.tools.system_values import SystemValue, get_system_value, resolve_system_value

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy
    from framework.tools.runtime_context import ToolRuntimeContext
    from framework.tools.tool import Tool

LOCKED_ARGUMENTS_KEY = "locked_arguments"
BOUND_ARGUMENTS_KEY = "bound_arguments"
# ``extra_metadata`` key of a tool call's request row: the argument values the framework filled into that call
# (applied locks, the label of each bound system value, and resolved model, council-models and reasoning-effort
# defaults), as they were when it ran.
FILLED_ARGUMENTS_KEY = "filled_arguments"
# Framework-owned call fields; a workspace never fixes or binds them.
UNLOCKABLE_ARGUMENT_NAMES: frozenset[str] = frozenset({"blocking", "runtime"})

LockableArgumentKind = Literal["chat_model", "enum"]
ModelArgumentKind = Literal["chat_model", "image_generation_model"]
# A model argument's validator, which names the kind of model the argument takes.
_MODEL_ARGUMENT_VALIDATORS: dict[Any, ModelArgumentKind] = {
    validate_json_schema_model_id: "chat_model",
    validate_image_generation_model_id: "image_generation_model",
}


class ModelArgumentUnavailableError(ToolError):
    """A tool call's model argument names a model the workspace cannot run; the model is never replaced.

    The message addresses the agent, which may pick another model. When a workspace admin fixed the argument, the
    agent cannot change it, and :func:`address_locked_argument_refusal` readdresses the refusal to the admin.
    ``alternatives`` are the models the agent may choose instead; ``None`` when ``reason`` already names them.
    """

    def __init__(
        self,
        *,
        tool_name: str,
        argument: str,
        model: str,
        purpose: str,
        reason: str,
        alternatives: list[str] | None,
    ) -> None:
        choices = "" if alternatives is None else f", or choose one of: {', '.join(alternatives) or '(none)'}"
        super().__init__(
            f"{argument} '{model}' cannot {purpose}: {reason} Omit {argument} to use the workspace default{choices}.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
        self.argument = argument
        self.locked_message = (
            f"The {argument} '{model}' a workspace admin fixed for tool '{tool_name}' is unavailable and cannot "
            f"{purpose}: {reason} A workspace admin needs to update this tool's lock on '{argument}'."
        )


def address_locked_argument_refusal(error: ToolError, locked_arguments: Mapping[str, Any]) -> None:
    """Readdress a refused model argument to the workspace admin when the workspace fixed that argument."""
    if isinstance(error, ModelArgumentUnavailableError) and error.argument in locked_arguments:
        error.message = error.locked_message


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


async def require_enabled_model_locks(
    tool: Tool, locked_arguments: Mapping[str, Any], *, tenant_id: str, session: AsyncSession
) -> None:
    """Refuse a fixed model argument, or a fixed council-models list, naming a model the workspace's model settings
    do not enable.

    Only the model settings are read: provider credentials are checked when the tool runs.

    Raises:
        ValueError: A model argument of ``tool`` is fixed to a model the workspace has not enabled.
    """
    from framework.services.tenant_llm_service import get_tenant_llm_service

    typed = _optional_arguments(tool)
    fixed_models: dict[str, list[str]] = {}
    for name, value in locked_arguments.items():
        if name not in typed:
            continue
        bare, metadata, _nullable = typed[name]
        if isinstance(value, str) and _model_argument_kind(bare, metadata) is not None:
            fixed_models[name] = [value]
        elif isinstance(value, list) and any(isinstance(item, WorkspaceDefaultCouncilModels) for item in metadata):
            fixed_models[name] = value
    if not fixed_models:
        return
    policy = await get_tenant_llm_service().get_model_policy(tenant_id, session=session)
    for name, models in fixed_models.items():
        for model in models:
            if not policy.is_model_enabled(model):
                raise ValueError(
                    f"Locked value for argument '{name}' of tool '{tool.name}' is invalid: model '{model}' is not "
                    "enabled in this workspace"
                )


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


def _model_argument_kind(bare: Any, metadata: tuple[Any, ...]) -> ModelArgumentKind | None:
    """The kind of model an argument takes, read from its validator; ``None`` for an argument that takes no model."""
    if bare is not str:
        return None
    kinds: set[ModelArgumentKind] = {
        _MODEL_ARGUMENT_VALIDATORS[item.func]
        for item in metadata
        if isinstance(item, AfterValidator) and item.func in _MODEL_ARGUMENT_VALIDATORS
    }
    if len(kinds) > 1:
        raise TypeError(f"A model argument takes one kind of model, not {sorted(kinds)}")
    return next(iter(kinds), None)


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


async def resolve_default_image_generation_model(tenant_id: str | None) -> str | None:
    """The image-generation model an unset image-model argument runs on: the tenant's default image model, resolved
    as the image generation service resolves it. ``None`` when no image model resolves."""
    from framework.llm.image_generation import ImageGenerationError
    from framework.services.image_generation_service import resolve_image_generation_model

    if tenant_id is None:
        return None
    try:
        return await resolve_image_generation_model(tenant_id, None)
    except ImageGenerationError:
        return None


@dataclass(frozen=True, slots=True)
class WorkspaceModels:
    """The models a workspace's tool model arguments resolve against: the model an unset argument of each kind runs
    on (``None`` when none resolves), and the image-generation models its model settings enable."""

    defaults: Mapping[ModelArgumentKind, str | None]
    image_generation_models: tuple[str, ...]


async def resolve_workspace_models(tenant_id: str, *, principal: Any, policy: TenantModelPolicy) -> WorkspaceModels:
    """The :class:`WorkspaceModels` of a tenant from its model ``policy``.

    Image models come from the model settings alone: provider credentials are checked when a tool runs, so a
    workspace whose key is missing still lists its tools.
    """
    from framework.services.image_generation_service import (
        choose_image_generation_model,
        enabled_image_generation_models,
    )

    image_models = enabled_image_generation_models(policy)
    return WorkspaceModels(
        defaults={
            "chat_model": await resolve_default_model(tenant_id, principal=principal, policy=policy),
            "image_generation_model": choose_image_generation_model(
                policy.default_image_generation_model, image_models
            ),
        },
        image_generation_models=tuple(image_models),
    )


async def resolve_chat_model_argument(
    model: str, *, argument: str, tool_name: str, purpose: str
) -> ResolvedTenantModel:
    """The chat model a tool call runs on when its ``argument`` names ``model``.

    A model the tenant cannot run with strict JSON Schema responses is refused with
    :class:`ModelArgumentUnavailableError` naming the models it can run, never replaced. ``purpose`` completes the
    refusal "model 'x' cannot ...".
    """
    from framework.context.tool_context import get_auth_principal, get_tenant_id
    from framework.execution.scoped_runtime import merge_runtime_effective_model_policy
    from framework.services.tenant_llm_service import (
        TenantModelPolicyError,
        chat_model_waterfall,
        get_tenant_llm_service,
        resolve_tenant_model,
    )

    tenant_id = get_tenant_id()
    try:
        return await resolve_tenant_model(tenant_id, model, allow_fallback=False, require_json_schema=True)
    except TenantModelPolicyError as error:
        policy = merge_runtime_effective_model_policy(
            await get_tenant_llm_service().get_model_policy(tenant_id), get_auth_principal()
        )
        raise ModelArgumentUnavailableError(
            tool_name=tool_name,
            argument=argument,
            model=model,
            purpose=purpose,
            reason=str(error),
            alternatives=chat_model_waterfall(policy, (), require_json_schema=True),
        ) from error


def argument_defaults(
    tool: Tool, values: Mapping[str, Any], default_models: Mapping[ModelArgumentKind, str | None]
) -> dict[str, str | None]:
    """The value each model and reasoning-effort argument of ``tool`` runs with when it is unset.

    ``values`` are the arguments already decided (supplied or locked) and ``default_models`` holds the workspace's
    default model of every kind ``tool`` takes (:func:`resolve_default_model`,
    :func:`resolve_default_image_generation_model`). A model argument defaults to the default model of its kind. A
    reasoning-effort argument defaults to the background effort of the chat model that runs: the chat-model
    argument's value when it has one, else the default chat model; it has no default when that model carries no
    reasoning control.
    """
    typed = _optional_arguments(tool)
    kinds = {name: _model_argument_kind(bare, metadata) for name, (bare, metadata, _nullable) in typed.items()}
    running_model = default_models.get("chat_model")
    for name, kind in kinds.items():
        if kind == "chat_model" and isinstance(values.get(name), str):
            running_model = values[name]
    defaults: dict[str, str | None] = {}
    for name, (bare, _metadata, _nullable) in typed.items():
        kind = kinds[name]
        if kind is not None:
            defaults[name] = default_models[kind]
        elif bare == ReasoningEffortValue:
            defaults[name] = _background_effort(running_model)
    return defaults


async def _seated_council_models(
    typed: Mapping[str, tuple[Any, tuple[Any, ...], bool]], decided: Mapping[str, Any]
) -> dict[str, list[str]]:
    """The workspace default council models each unset council-models argument seats for this call.

    An argument whose seating is refused (its size argument is not a council size, or the workspace list is too
    short) stays unset; the tool refuses the call with the reason when it runs.
    """
    seats = {
        name: marker
        for name, (_bare, metadata, _nullable) in typed.items()
        if decided.get(name) is None
        for marker in metadata
        if isinstance(marker, WorkspaceDefaultCouncilModels)
    }
    if not seats:
        return {}
    from framework.context.tool_context import get_tenant_id
    from framework.services.tenant_llm_service import get_tenant_llm_service

    default_council_models = (await get_tenant_llm_service().get_model_policy(get_tenant_id())).default_council_models
    seated: dict[str, list[str]] = {}
    for name, marker in seats.items():
        try:
            seated[name] = marker.seat(default_council_models, decided)
        except ValueError:
            continue
    return seated


async def framework_filled_arguments(
    tool: Tool, arguments: Mapping[str, Any], locked_arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """The argument values the framework fills into one call of ``tool``.

    Every fixed value, the label of every bound system value (the value itself is resolved when the call runs and
    is never recorded), plus the resolved default of each model, council-models and reasoning-effort argument that
    the call and the locks leave unset, so the tool receives the concrete models it runs on. Empty for a call that
    supplies a locked argument, which is refused before it runs.
    """
    from framework.context.tool_context import get_tenant_id

    if locked_arguments.keys() & arguments.keys():
        return {}
    filled = shown_locked_arguments(locked_arguments)
    decided = {**arguments, **locked_arguments}
    typed = _optional_arguments(tool)
    filled.update(await _seated_council_models(typed, decided))
    kinds = {name: _model_argument_kind(bare, metadata) for name, (bare, metadata, _nullable) in typed.items()}
    unset = [
        name
        for name, (bare, _metadata, _nullable) in typed.items()
        if decided.get(name) is None and (kinds[name] is not None or bare == ReasoningEffortValue)
    ]
    if not unset:
        return filled
    needed_kinds = {kind for name, kind in kinds.items() if kind is not None and not isinstance(decided.get(name), str)}
    tenant_id = get_tenant_id()
    default_models: dict[ModelArgumentKind, str | None] = {
        "chat_model": await resolve_default_model(tenant_id) if "chat_model" in needed_kinds else None,
        "image_generation_model": (
            await resolve_default_image_generation_model(tenant_id)
            if "image_generation_model" in needed_kinds
            else None
        ),
    }
    defaults = argument_defaults(tool, decided, default_models)
    filled.update({name: defaults[name] for name in unset if defaults[name] is not None})
    return filled


def lockable_arguments(
    tool: Tool, locked_arguments: Mapping[str, Any], workspace_models: WorkspaceModels
) -> list[LockableArgument]:
    """The optional model and string-choice arguments of ``tool``, classified by their types.

    A chat-model argument is ``chat_model``. An image-generation-model argument is an ``enum`` of the image models
    the workspace can run. ``resolved_default`` is the value a run fills in for an unset argument
    (:func:`argument_defaults` with the workspace's locks), or a choice argument's own declared default.
    """
    defaults = argument_defaults(tool, locked_arguments, workspace_models.defaults)
    described: list[LockableArgument] = []
    for name, (bare, metadata, nullable) in _optional_arguments(tool).items():
        kind = _model_argument_kind(bare, metadata)
        if kind == "chat_model":
            described.append(
                LockableArgument(
                    name=name, kind="chat_model", options=None, nullable=nullable, resolved_default=defaults[name]
                )
            )
            continue
        if kind == "image_generation_model":
            described.append(
                LockableArgument(
                    name=name,
                    kind="enum",
                    options=list(workspace_models.image_generation_models),
                    nullable=nullable,
                    resolved_default=defaults[name],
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
