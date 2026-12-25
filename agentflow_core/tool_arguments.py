# pyright: reportCallIssue=false, reportArgumentType=false
"""
Clean parameter validation for tools.

This module provides simple, robust validation:
1. Pydantic model generation from function signatures
2. Optional model generation from JSON-schema-like tool schemas (UI-created tools)
3. Clear validation error messages
4. No silent fallbacks (fail fast and clear)
"""

import ast
from dataclasses import dataclass
import inspect
import json
import re
from types import UnionType
from typing import Annotated, Any, ClassVar, Literal, Self, Union, cast, get_args, get_origin, get_type_hints
import warnings

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic.fields import FieldInfo

from agentflow_core.exceptions import MalformedSchemaError, ToolValidationError
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

_JSON_SCHEMA_TYPE_TO_PYTHON: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "null": type(None),
    "object": dict[str, Any],
    "array": list[Any],
}

_STRICT_JSON_SCHEMA_TYPE_TO_PYTHON: dict[str, Any] = {
    "string": StrictStr,
    "integer": StrictInt,
    "number": StrictFloat,
    "boolean": StrictBool,
    "null": type(None),
}

_NAME_ERROR_PATTERN = re.compile(r"name '([^']+)' is not defined")


def _annotation_source(annotation: Any) -> str | None:
    if annotation is inspect.Parameter.empty:
        return None
    forward_arg = getattr(annotation, "__forward_arg__", None)
    if isinstance(forward_arg, str) and forward_arg:
        return forward_arg
    if isinstance(annotation, str):
        return annotation
    return None


def _annotation_references_name(annotation: Any, missing_name: str) -> bool:
    source = _annotation_source(annotation)
    if not source:
        return False
    if source == missing_name:
        return True

    try:
        parsed = ast.parse(source, mode="eval")
    except SyntaxError:
        return False

    return any(isinstance(node, ast.Name) and node.id == missing_name for node in ast.walk(parsed))


def _type_hint_resolution_error(func_name: str, sig: inspect.Signature, error: Exception) -> MalformedSchemaError:
    missing_name_match = _NAME_ERROR_PATTERN.search(str(error))
    missing_name = missing_name_match.group(1) if missing_name_match else None

    matching_parameters: list[str] = []
    if missing_name:
        for param_name, param in sig.parameters.items():
            if _annotation_references_name(param.annotation, missing_name):
                matching_parameters.append(param_name)

    details: dict[str, Any] = {
        "function": func_name,
        "error_type": type(error).__name__,
        "error_message": str(error),
    }
    if missing_name:
        details["unresolved_name"] = missing_name
    if matching_parameters:
        details["parameters"] = matching_parameters

    if matching_parameters:
        return MalformedSchemaError(
            (
                f"Failed to resolve type hints for {func_name}: unresolved annotation "
                f"{missing_name!r} on parameter(s): {', '.join(matching_parameters)}"
            ),
            details=details,
        )
    if missing_name:
        return MalformedSchemaError(
            f"Failed to resolve type hints for {func_name}: unresolved annotation {missing_name!r}: {error}",
            details=details,
        )
    return MalformedSchemaError(
        f"Failed to resolve type hints for {func_name}: {type(error).__name__}: {error}",
        details=details,
    )


@dataclass(frozen=True)
class AppliesWhen:
    """Field metadata: accept a non-null value only while ``param`` is one of ``values``.

    Declare it on an optional tool parameter, e.g.
    ``query: Annotated[str | None, AppliesWhen("action", ("search",), required=True)] = None``, or on an optional
    field of a ``ToolArgumentModel`` nested in tool arguments. The model rejects a value outside the condition (and,
    with ``required``, a missing value inside it) at the tool boundary, and the same rule is appended to the field's
    JSON schema description, so the schema a model sees states the contract the tool enforces.
    """

    param: str
    values: tuple[str, ...]
    required: bool = False

    @property
    def condition(self) -> str:
        if len(self.values) == 1:
            return f"{self.param} is {self.values[0]!r}"
        return f"{self.param} is one of {', '.join(repr(value) for value in self.values)}"

    @property
    def description(self) -> str:
        applicability = "Required" if self.required else "Only valid"
        return f"{applicability} when {self.condition}; otherwise omit it or pass null."


def _applicability_rules(model: type[BaseModel]) -> dict[str, AppliesWhen]:
    rules: dict[str, AppliesWhen] = {}
    for field_name, field in model.model_fields.items():
        declared = [metadata for metadata in field.metadata if isinstance(metadata, AppliesWhen)]
        if len(declared) > 1:
            raise ValueError(f"Field '{field_name}' may declare at most one AppliesWhen rule")
        if not declared:
            continue
        if field.is_required() or field.default is not None:
            raise ValueError(f"AppliesWhen parameter '{field_name}' must default to None")
        rules[field_name] = declared[0]
    unknown_conditions = sorted({rule.param for rule in rules.values()} - set(model.model_fields))
    if unknown_conditions:
        raise ValueError(f"AppliesWhen references unknown parameter(s): {', '.join(unknown_conditions)}")
    return rules


def _describe_applicability(schema: dict[str, Any], model: type["ToolArgumentModel"]) -> None:
    properties = schema["properties"]
    for field_name, rule in model.applicability_rules.items():
        field = model.model_fields[field_name]
        (key,) = {field_name, field.alias, field.serialization_alias} & properties.keys()
        description = properties[key].get("description")
        properties[key]["description"] = f"{description} {rule.description}" if description else rule.description


class ToolArgumentModel(BaseModel):
    """Base for tool argument models: forbids unknown keys and enforces ``AppliesWhen`` field rules."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_describe_applicability)

    applicability_rules: ClassVar[dict[str, AppliesWhen]] = {}

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        cls.applicability_rules = _applicability_rules(cls)

    @model_validator(mode="after")
    def _enforce_applicability(self) -> Self:
        for field_name, rule in self.applicability_rules.items():
            value = getattr(self, field_name)
            applies = getattr(self, rule.param) in rule.values
            if value is not None and not applies:
                raise ValueError(f"{field_name} is only valid when {rule.condition}")
            if value is None and applies and rule.required:
                raise ValueError(f"{field_name} is required when {rule.condition}")
        return self


def _inline_local_refs(node: Any, defs: dict[str, Any], ref_stack: tuple[str, ...] = ()) -> Any:
    """
    Inline local JSON Schema refs (e.g. "#/$defs/Foo") into the node.

    OpenAI tool schemas are more reliable when nested refs are expanded inline.
    """
    if isinstance(node, list):
        return [_inline_local_refs(item, defs, ref_stack) for item in node]

    if not isinstance(node, dict):
        return node

    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        def_name = ref.removeprefix("#/$defs/")
        target = defs.get(def_name)
        if isinstance(target, dict):
            if def_name in ref_stack:
                # Self-referential schemas (e.g. tree-shaped filter nodes) cannot
                # be fully inlined for the OpenAI tool-schema dialect. The cycle
                # terminator falls back to a permissive ``{"type": "object"}`` —
                # tool-side pydantic validation still rejects bad shapes via the
                # typed parameter annotation, so the schema only needs to be
                # well-formed at the JSON-Schema level. Overrides on the
                # referencing node (e.g. ``description``) are preserved.
                overrides = {k: v for k, v in node.items() if k != "$ref"}
                fallback: dict[str, Any] = {"type": "object"}
                if overrides:
                    fallback.update(
                        {key: _inline_local_refs(value, defs, ref_stack) for key, value in overrides.items()}
                    )
                return fallback

            # Preserve non-$ref keys on the referencing node as overrides.
            overrides = {k: v for k, v in node.items() if k != "$ref"}
            merged = {**target, **overrides}
            return _inline_local_refs(merged, defs, ref_stack + (def_name,))

        raise MalformedSchemaError(f"Unresolved local JSON schema ref '#/$defs/{def_name}'")

    return {key: _inline_local_refs(value, defs, ref_stack) for key, value in node.items()}


def _json_schema_to_python_type(
    prop_name: str,
    prop_schema: dict[str, Any],
    *,
    strict_primitives: bool = False,
) -> Any:
    """
    Map a limited JSON-schema property definition to a Python type.

    Supports:
    - primitive `type`
    - `anyOf` unions composed of supported JSON types
    - `enum` for constrained values (mapped to Literal)
    - array item typing for simple primitives/enums
    - object value typing through `additionalProperties`
    """
    any_of = prop_schema.get("anyOf")
    if any_of is not None:
        if not isinstance(any_of, list) or not any_of:
            raise MalformedSchemaError(f"OpenAI tool schema anyOf for '{prop_name}' must be a non-empty list")
        union_types: list[Any] = []
        for index, branch in enumerate(any_of):
            if not isinstance(branch, dict):
                raise MalformedSchemaError(
                    f"OpenAI tool schema anyOf branch {index} for '{prop_name}' must be an object"
                )
            branch_type = _json_schema_to_python_type(
                f"{prop_name}.anyOf[{index}]",
                branch,
                strict_primitives=True,
            )
            # Strict recursion raises for unsupported types at any nesting depth
            # before a permissive ``Any`` can enter the union.
            if branch_type not in union_types:
                union_types.append(branch_type)
        if len(union_types) == 1:
            return union_types[0]
        # typeshed declares the typing special forms as type-expression-only; at runtime they are subscriptable.
        return cast(Any, Union)[tuple(union_types)]

    enum_values = prop_schema.get("enum")
    if isinstance(enum_values, list) and enum_values:
        try:
            # Build Literal[value1, value2, ...] dynamically; unhashable values cannot be Literal arguments.
            return cast(Any, Literal)[tuple(enum_values)]
        except TypeError:
            logger.warning(
                f"Failed to apply enum constraint for '{prop_name}', falling back to basic type mapping.",
                event="tool.schema.enum_constraint_failed",
            )

    json_type = prop_schema.get("type")
    if json_type == "array":
        item_schema = prop_schema.get("items")
        if isinstance(item_schema, dict):
            item_type = _json_schema_to_python_type(
                f"{prop_name}[]",
                item_schema,
                strict_primitives=strict_primitives,
            )
            return list[item_type]
        return list[Any]

    if json_type == "object":
        additional_properties = prop_schema.get("additionalProperties")
        if isinstance(additional_properties, dict):
            value_type = _json_schema_to_python_type(
                f"{prop_name}.*",
                additional_properties,
                strict_primitives=strict_primitives,
            )
            return dict[str, value_type]
        return dict[str, Any]

    if strict_primitives:
        strict_type = _STRICT_JSON_SCHEMA_TYPE_TO_PYTHON.get(json_type, Any)
        if strict_type is Any:
            raise MalformedSchemaError(f"OpenAI tool schema type for '{prop_name}' is not supported: {json_type!r}")
        return strict_type
    return _JSON_SCHEMA_TYPE_TO_PYTHON.get(json_type, Any)


def _optional_container_default_factory(py_type: Any) -> type[list] | type[dict] | None:
    """Return a safe default factory for optional JSON container params."""
    origin = get_origin(py_type)
    if py_type is list or origin is list:
        return list
    if py_type is dict or origin is dict:
        return dict
    return None


def _field_description_from_annotation(annotation: Any) -> str | None:
    """Return an unambiguous Field(description=...) carried by an annotation."""
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        for metadata in reversed(args[1:]):
            if isinstance(metadata, FieldInfo) and metadata.description:
                return metadata.description
        return None

    if origin in {Union, UnionType}:
        descriptions = {
            description
            for arg in get_args(annotation)
            if arg is not type(None) and (description := _field_description_from_annotation(arg))
        }
        if len(descriptions) > 1:
            joined = ", ".join(repr(description) for description in sorted(descriptions))
            raise ValueError(f"Conflicting Field descriptions in union annotation: {joined}")
        return next(iter(descriptions), None)

    return None


def create_model_from_openai_schema(schema: dict[str, Any] | None, *, model_name: str) -> type[BaseModel] | None:
    """
    Create a Pydantic model from an OpenAI-style JSON schema:
    {"type":"object","properties":{...},"required":[...]}

    This is intentionally conservative: it validates required fields and basic types,
    without attempting complex JSON Schema features.
    """
    if not schema or not isinstance(schema, dict):
        return None
    if schema.get("type") != "object":
        return None

    properties = schema.get("properties", {})
    if properties is None:
        properties = {}
    raw_required = schema.get("required", [])
    if raw_required is None:
        raw_required = []
    if not isinstance(properties, dict):
        return None
    if not isinstance(raw_required, list) or not all(isinstance(name, str) and name for name in raw_required):
        raise MalformedSchemaError("OpenAI tool schema 'required' must be a list of non-empty strings")
    required = set(raw_required)
    if len(required) != len(raw_required):
        raise MalformedSchemaError("OpenAI tool schema 'required' entries must be unique")
    unknown_required = required - set(properties)
    if unknown_required:
        raise MalformedSchemaError(
            f"OpenAI tool schema requires unknown parameter(s): {', '.join(sorted(unknown_required))}"
        )

    fields: dict[str, tuple[Any, FieldInfo]] = {}
    for prop_name, prop_schema in properties.items():
        if not isinstance(prop_name, str) or not prop_name:
            continue
        if not isinstance(prop_schema, dict):
            prop_schema = {}

        py_type = _json_schema_to_python_type(prop_name, prop_schema)
        # Keep missing descriptions absent so schema audits can see gaps instead of placeholder text.
        description = prop_schema.get("description")

        field_kwargs = {"description": description} if description else {}
        if prop_name in required:
            fields[prop_name] = (py_type, Field(**field_kwargs))
        elif "default" in prop_schema:
            fields[prop_name] = (py_type, Field(default=prop_schema["default"], **field_kwargs))
        else:
            default_factory = _optional_container_default_factory(py_type)
            if default_factory is not None:
                fields[prop_name] = (py_type, Field(default_factory=default_factory, **field_kwargs))
            else:
                fields[prop_name] = (py_type, Field(default=None, **field_kwargs))

    if not fields:
        return None

    model_config = ConfigDict(extra="forbid")
    return create_model(model_name, __config__=model_config, **fields)


def parse_tool_input_to_args(*, tool_name: str, raw_input: Any) -> dict[str, Any]:
    """
    Parse tool input into an args dict with strict JSON handling.

    - dict inputs are passed through as-is
    - string inputs MUST be valid JSON objects
    - All other input types raise ToolValidationError

    Schema validation against the tool's Pydantic model happens later in
    ``validate_parameters_clean`` (called by ``Tool._parse_and_validate_input``
    after the ``blocking`` control flag is stripped). Doing it here would
    reject the ``blocking`` flag and double-validate on the ``Tool.run`` path.
    """
    if isinstance(raw_input, dict):
        return raw_input

    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except json.JSONDecodeError as e:
            raise ToolValidationError(
                message=f"Invalid JSON input for tool '{tool_name}': {e}",
                tool_name=tool_name,
                details={"raw_input": raw_input[:500]},
            ) from e

        if not isinstance(parsed, dict):
            raise ToolValidationError(
                message=f"Tool '{tool_name}' expected a JSON object. Got {type(parsed).__name__}: {parsed}",
                tool_name=tool_name,
                details={"parsed_type": type(parsed).__name__, "parsed_value": parsed},
            )
        return parsed

    raise ToolValidationError(
        message=f"Unsupported input type for tool '{tool_name}': {type(raw_input).__name__}",
        tool_name=tool_name,
        details={"raw_type": type(raw_input).__name__},
    )


def validate_pydantic_arguments_preserving_explicit_nulls(
    args_schema: Any,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Validate tool-call args while preserving fields explicitly set to null."""
    validated_args = args_schema.model_validate(arguments)
    updated_args = validated_args.model_dump(mode="json", exclude_none=True)
    for field_name in validated_args.model_fields_set:
        if getattr(validated_args, field_name, None) is None:
            updated_args[field_name] = None
    return updated_args


def create_model_from_signature(
    func: Any,
    func_name: str,
    param_descriptions: dict[str, str] | None = None,
    exclude_parameters: set[str] | frozenset[str] | None = None,
) -> type[BaseModel] | None:
    """
    Create a simple Pydantic model from function signature.

    This creates a basic Pydantic model with type hints and descriptions.

    Args:
        func: Function to analyze
        func_name: Name of the function
        param_descriptions: Optional parameter descriptions
        exclude_parameters: Parameter names the framework supplies, left out of the model

    Returns:
        Pydantic model class or None if no parameters
    """
    if not func:
        return None

    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError) as e:
        raise MalformedSchemaError(f"Failed to read signature for {func_name}: {e}") from e

    try:
        type_hints = get_type_hints(func, include_extras=True)
    except (NameError, ValueError, TypeError, RuntimeError) as e:
        raise _type_hint_resolution_error(func_name, sig, e) from e

    param_descriptions = param_descriptions or {}
    excluded = exclude_parameters or set()

    fields: dict[str, tuple[Any, FieldInfo]] = {}

    for param_name, param in sig.parameters.items():
        # Skip self, cls, *args, **kwargs
        if param_name in ("self", "cls"):
            continue
        if param_name in excluded:
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue

        param_type = type_hints.get(param_name, Any)
        if param_name in param_descriptions:
            description = param_descriptions[param_name]
        else:
            description = _field_description_from_annotation(param_type)
        field_kwargs = {"description": description} if description else {}

        if param.default is param.empty:
            fields[param_name] = (param_type, Field(**field_kwargs))
        else:
            fields[param_name] = (param_type, Field(default=param.default, **field_kwargs))

    if not fields:
        return None

    # Pydantic emits a UserWarning at class creation when a field shadows a
    # parent attribute (e.g. `schema` shadows `BaseModel.schema()`); that's
    # cosmetic — instance access resolves to the field, not the deprecated
    # method — so suppress it to keep tool discovery quiet for tools whose
    # natural parameter names collide.
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r'Field name ".*" in ".*" shadows an attribute in parent ".*"',
                category=UserWarning,
            )
            return create_model(f"{func_name}Parameters", __base__=ToolArgumentModel, **fields)
    except (ValueError, TypeError, RuntimeError) as e:
        raise MalformedSchemaError(f"Failed to create parameter model for {func_name}: {e}") from e


def validate_parameters_clean(args: dict[str, Any], param_model: type[BaseModel], tool_name: str) -> dict[str, Any]:
    """
    Validate parameters using clean validation.

    This approach is simple and robust:
    1. Try to validate with Pydantic
    2. If it fails, create a clear, structured error message
    3. No auto-conversion - fail fast and clear

    Args:
        args: Arguments to validate
        param_model: Pydantic model for validation
        tool_name: Name of the tool (for error reporting)

    Returns:
        The validated arguments as plain data: the record used for approval payloads, logging, redaction and
        persistence. ``typed_call_arguments`` turns this record into the declared types for the function call.

    Raises:
        ToolValidationError: If validation fails
    """
    try:
        validated_model = param_model(**args)
        return validated_model.model_dump(by_alias=True, exclude_unset=True)

    except ValidationError as e:
        # Create structured error message for LLM recovery
        error_details = []
        for error in e.errors():
            field_name = ".".join(str(loc) for loc in error["loc"])
            error_type = error["type"]
            message = error["msg"]

            error_details.append(
                {
                    "field": field_name,
                    "error_type": error_type,
                    "message": message,
                    "input_value": error.get("input", "not provided"),
                }
            )

        # Create detailed error context
        required_fields = [name for name, field in param_model.model_fields.items() if field.is_required()]
        optional_fields = [name for name, field in param_model.model_fields.items() if not field.is_required()]
        valid_fields = required_fields + optional_fields
        error_context = {
            "tool_name": tool_name,
            "validation_errors": error_details,
            "provided_args": args,
            "required_fields": required_fields,
            "optional_fields": optional_fields,
            "valid_fields": valid_fields,
        }

        # Create human-readable error message
        error_messages = []
        for detail in error_details:
            if detail["error_type"] == "missing":
                error_messages.append(f"Missing required parameter '{detail['field']}'")
            elif detail["error_type"] == "extra_forbidden":
                error_messages.append(f"Unknown parameter '{detail['field']}'. Valid parameters: {valid_fields}")
            elif detail["error_type"] == "type_error":
                error_messages.append(f"Parameter '{detail['field']}' has wrong type: {detail['message']}")
            elif not detail["field"]:
                error_messages.append(detail["message"])
            else:
                error_messages.append(f"Parameter '{detail['field']}': {detail['message']}")

        error_summary = "; ".join(error_messages)

        llm_message = f"Parameter validation failed for tool '{tool_name}':\n\n{error_summary}"
        # The parameter lists only help when a name is missing or unknown; for a bad value they suggest a naming fault.
        if any(detail["error_type"] in {"missing", "extra_forbidden"} for detail in error_details):
            llm_message += f"""

Required parameters: {error_context["required_fields"]}
Optional parameters: {error_context["optional_fields"]}
You provided: {list(args.keys())}

Please check the parameter names, types, and ensure all required parameters are provided."""

        raise ToolValidationError(message=llm_message, tool_name=tool_name, details=error_context) from e

    except Exception as e:
        # Handle any other validation errors
        error_context = {
            "tool_name": tool_name,
            "provided_args": args,
            "error_type": "unexpected_validation_error",
            "error_message": str(e),
        }

        raise ToolValidationError(
            message=f"Unexpected validation error for tool '{tool_name}': {str(e)}",
            tool_name=tool_name,
            details=error_context,
        ) from e


def typed_call_arguments(validated_args: dict[str, Any], param_model: type[BaseModel]) -> dict[str, Any]:
    """Return validated tool arguments as the declared parameter types (models, lists of models, enums).

    ``validated_args`` is the plain-data record from ``validate_parameters_clean`` (possibly replaced by an approver's
    validated modification). Only the parameters the caller set are returned, so omitted ones keep the function's
    own defaults.
    """
    validated_model = param_model.model_validate(validated_args)
    return {
        field.alias or name: getattr(validated_model, name)
        for name, field in param_model.model_fields.items()
        if name in validated_model.model_fields_set
    }


def get_parameter_schema_clean(param_model: type[BaseModel], *, tool_name: str | None = None) -> dict[str, Any]:
    """
    Get OpenAI-compatible schema from Pydantic model.

    This creates a clean, simple schema without complex patterns.

    Args:
        param_model: Pydantic model
        tool_name: Optional registered tool name to include in schema errors

    Returns:
        OpenAI-compatible schema dict
    """
    schema_owner = f"tool '{tool_name}'" if tool_name else param_model.__name__

    try:
        schema = param_model.model_json_schema(by_alias=True)
        defs = schema.get("$defs") or {}

        # Clean up the schema for OpenAI
        properties = _inline_local_refs(schema.get("properties", {}), defs)
        required = schema.get("required", [])

        # Remove Pydantic-specific fields while preserving actual property names.
        # Keys like "title" are valid parameter names inside a properties mapping.
        def _strip_pydantic_metadata(value: Any, *, in_properties_map: bool = False) -> Any:
            if isinstance(value, list):
                return [_strip_pydantic_metadata(item) for item in value]
            if not isinstance(value, dict):
                return value

            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if in_properties_map:
                    cleaned[key] = _strip_pydantic_metadata(item)
                    continue

                if key in {"title", "examples", "$defs"}:
                    continue

                if key == "properties" and isinstance(item, dict):
                    cleaned[key] = _strip_pydantic_metadata(item, in_properties_map=True)
                    continue

                cleaned[key] = _strip_pydantic_metadata(item)

            return cleaned

        properties = _strip_pydantic_metadata(properties, in_properties_map=True)
        if not isinstance(properties, dict):
            raise MalformedSchemaError(
                f"Generated parameter schema for {schema_owner} has non-object properties",
                details={"tool_name": tool_name, "model": param_model.__name__},
            )
        if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
            raise MalformedSchemaError(
                f"Generated parameter schema for {schema_owner} has malformed required metadata",
                details={"tool_name": tool_name, "model": param_model.__name__, "required": required},
            )
        if param_model.model_fields and not properties:
            field_names = ", ".join(sorted(param_model.model_fields))
            raise MalformedSchemaError(
                f"Generated empty parameter schema for {schema_owner} despite field(s): {field_names}",
                details={
                    "tool_name": tool_name,
                    "model": param_model.__name__,
                    "fields": sorted(param_model.model_fields),
                },
            )
        required_without_properties = sorted(set(required) - set(properties))
        if required_without_properties:
            field_names = ", ".join(required_without_properties)
            raise MalformedSchemaError(
                (
                    f"Generated parameter schema for {schema_owner} requires field(s) "
                    f"missing from properties: {field_names}"
                ),
                details={
                    "tool_name": tool_name,
                    "model": param_model.__name__,
                    "required_missing_properties": required_without_properties,
                    "properties": sorted(properties),
                },
            )

        return {"type": "object", "properties": properties, "required": required}

    except (ValueError, TypeError, RuntimeError) as e:
        raise MalformedSchemaError(
            f"Failed to generate parameter schema for {schema_owner}: {e}",
            details={
                "tool_name": tool_name,
                "model": param_model.__name__,
                "error_type": type(e).__name__,
                "error_message": str(e),
            },
        ) from e


def _collapse_nullable_any_of(branches: list[Any]) -> dict[str, Any] | None:
    """``anyOf: [<schema>, {"type": "null"}]`` -> that schema, made nullable.

    Pydantic spells ``X | None`` as a two-branch ``anyOf``. ``type: [X, "null"]``
    is the identical JSON Schema at roughly half the tokens. Only fires when
    exactly one non-null branch remains and it carries a plain string ``type``;
    a union of two real types keeps its ``anyOf`` untouched.
    """
    nulls = [b for b in branches if isinstance(b, dict) and b.get("type") == "null" and len(b) == 1]
    others = [b for b in branches if not (isinstance(b, dict) and b.get("type") == "null" and len(b) == 1)]
    if len(nulls) != 1 or len(others) != 1:
        return None
    only = others[0]
    if not isinstance(only, dict) or not isinstance(only.get("type"), str):
        return None
    # Value constraints also apply to null; keep the separate branch that permits it.
    if "enum" in only or "const" in only:
        return None
    return {**only, "type": [only["type"], "null"]}


_NULLABLE_SCHEMA_ANNOTATIONS = frozenset(
    {"$comment", "default", "deprecated", "description", "examples", "readOnly", "title", "writeOnly"}
)


def compact_tool_schema(node: Any) -> Any:
    """Compact redundant nullable-union wrappers without changing annotations.

    Tool schemas are re-sent on every LLM call, and measured against the
    Responses API their size moves TTFT directly. Pydantic's nullable-union
    wrapper is redundant: the same accepted values can be expressed by one
    schema with a two-item ``type`` array.

    Semantics-preserving only: no description, constraint, enum, or required
    entry is touched.
    """
    if isinstance(node, list):
        return [compact_tool_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    compacted: dict[str, Any] = {}
    for key, value in node.items():
        if key == "anyOf" and isinstance(value, list) and set(node) - {"anyOf"} <= _NULLABLE_SCHEMA_ANNOTATIONS:
            collapsed = _collapse_nullable_any_of(value)
            if collapsed is not None:
                for merged_key, merged_value in collapsed.items():
                    compacted[merged_key] = compact_tool_schema(merged_value)
                continue
        compacted[key] = compact_tool_schema(value)
    return compacted
