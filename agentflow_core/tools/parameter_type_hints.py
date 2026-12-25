"""Display-oriented parameter type hints for tool catalog responses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import NoneType, UnionType
from typing import Annotated, Any, ForwardRef, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel
from typing_extensions import NotRequired, Required, is_typeddict

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data

_LIST_ORIGINS = {list, Sequence}
_SET_ORIGINS = {set, frozenset}
logger = get_logger()


def _unwrap_annotation(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin in {Annotated, Required, NotRequired}:
        args = get_args(annotation)
        return _unwrap_annotation(args[0]) if args else Any
    return annotation


def _type_name(annotation: Any) -> str:
    if isinstance(annotation, ForwardRef):
        return annotation.__forward_arg__
    if annotation is Any:
        return "Any"
    if annotation in {None, NoneType}:
        return "None"

    module = getattr(annotation, "__module__", "")
    name = getattr(annotation, "__name__", "")
    if module == "pandas.core.frame" and name == "DataFrame":
        return "pd.DataFrame"
    if name:
        return name

    text = str(annotation)
    return text.removeprefix("typing.").removeprefix("typing_extensions.")


def format_type_hint(annotation: Any) -> str:
    """Return a compact Python-ish label for a type annotation."""

    annotation = _unwrap_annotation(annotation)
    origin = get_origin(annotation)

    if origin in {Union, UnionType}:
        parts = [format_type_hint(arg) for arg in get_args(annotation)]
        return " | ".join(dict.fromkeys(parts))

    if origin in _LIST_ORIGINS:
        args = get_args(annotation)
        item_label = format_type_hint(args[0]) if args else "Any"
        return f"{item_label}[]"

    if origin in _SET_ORIGINS:
        args = get_args(annotation)
        item_label = format_type_hint(args[0]) if args else "Any"
        return f"{_type_name(origin)}[{item_label}]"

    if origin is tuple:
        args = get_args(annotation)
        if len(args) == 2 and args[1] is Ellipsis:
            return f"tuple[{format_type_hint(args[0])}, ...]"
        return f"tuple[{', '.join(format_type_hint(arg) for arg in args)}]" if args else "tuple"

    if origin in {dict, Mapping}:
        args = get_args(annotation)
        if len(args) == 2:
            return f"dict[{format_type_hint(args[0])}, {format_type_hint(args[1])}]"
        return "dict"

    if origin is not None:
        args = get_args(annotation)
        origin_name = _type_name(origin)
        if args:
            return f"{origin_name}[{', '.join(format_type_hint(arg) for arg in args)}]"
        return origin_name

    return _type_name(annotation)


def _model_fields_for(annotation: Any) -> dict[str, Any] | None:
    annotation = _unwrap_annotation(annotation)

    if is_typeddict(annotation):
        try:
            return get_type_hints(annotation, include_extras=True)
        except (NameError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to resolve type hints for TypedDict",
                event="tool.parameter_type_hints_unresolved",
                data={"annotation": repr(annotation), **exception_log_data(exc)},
            )
            return dict(getattr(annotation, "__annotations__", {}) or {})

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {
            name: field.annotation for name, field in annotation.model_fields.items() if field.annotation is not None
        }

    return None


def _collect_nested_type_hints(
    annotation: Any,
    *,
    prefix: str,
    output: dict[str, str],
    stack: tuple[int, ...] = (),
) -> None:
    annotation = _unwrap_annotation(annotation)
    annotation_id = id(annotation)
    if annotation_id in stack:
        return
    stack = (*stack, annotation_id)

    origin = get_origin(annotation)
    if origin in {Union, UnionType}:
        for arg in get_args(annotation):
            if arg not in {None, NoneType}:
                _collect_nested_type_hints(arg, prefix=prefix, output=output, stack=stack)
        return

    if origin in _LIST_ORIGINS:
        args = get_args(annotation)
        if args:
            _collect_nested_type_hints(args[0], prefix=prefix, output=output, stack=stack)
        return

    if origin in {dict, Mapping}:
        args = get_args(annotation)
        if len(args) == 2:
            _collect_nested_type_hints(args[1], prefix=prefix, output=output, stack=stack)
        return

    fields = _model_fields_for(annotation)
    if not fields:
        return

    for field_name, field_annotation in fields.items():
        child_annotation = _unwrap_annotation(field_annotation)
        child_path = f"{prefix}.{field_name}"
        output[child_path] = format_type_hint(child_annotation)
        _collect_nested_type_hints(child_annotation, prefix=child_path, output=output, stack=stack)


def build_parameter_type_hints(param_model: type[BaseModel] | None) -> dict[str, str]:
    """Build path-keyed display type hints from a tool parameter model."""

    if param_model is None:
        return {}

    output: dict[str, str] = {}
    for field_name, field in param_model.model_fields.items():
        annotation = field.annotation
        if annotation is None:
            continue
        output[field_name] = format_type_hint(annotation)
        _collect_nested_type_hints(annotation, prefix=field_name, output=output)
    return output
