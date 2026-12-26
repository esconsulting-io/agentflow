"""SEC-5/principal-*: the authenticated principal is read untyped (``getattr`` or a ``principal: Any`` parameter)."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# Names the code base gives an AuthenticatedPrincipal (parameters, locals, attributes).
_PRINCIPAL_NAMES = frozenset({"principal", "current_user", "current_principal"})
# Fields only AuthenticatedPrincipal carries: `getattr(x, "<one of these>")` reads a principal whatever `x` is.
_PRINCIPAL_FIELDS = frozenset(
    {
        "token_use",
        "token_claims",
        "token_scopes",
        "credential_identity",
        "delegated_actor",
        "principal_kind",
        "auth0_client_id",
        "runtime_provider",
        "runtime_scope_path",
        "runtime_effective_config",
        "runtime_budget_context",
        "runtime_run_budget",
        "runtime_context",
        "runtime_model_policy_overlay",
        "has_personal_account",
    }
)
_UNTYPED = frozenset({"Any", "object", "typing.Any"})


def _is_principal_name(node: ast.expr) -> bool:
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return name in _PRINCIPAL_NAMES or name.endswith("_principal")


def _is_untyped(annotation: ast.expr | None) -> bool:
    """``Any``, ``object``, ``Any | None``, ``Optional[Any]`` (also as a string annotation)."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return False
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        parts = [annotation.left, annotation.right]
        return any(_is_untyped(part) for part in parts) and all(
            _is_untyped(part) or (isinstance(part, ast.Constant) and part.value is None) for part in parts
        )
    if isinstance(annotation, ast.Subscript) and ast.unparse(annotation.value) in {"Optional", "typing.Optional"}:
        return _is_untyped(annotation.slice)
    return ast.unparse(annotation) in _UNTYPED


def check_getattr(file: SourceFile):
    for node in file.of(ast.Call):
        if not (isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2):
            continue
        target, field = node.args[0], node.args[1]
        if not (isinstance(field, ast.Constant) and isinstance(field.value, str)):
            continue
        if field.value in _PRINCIPAL_FIELDS or _is_principal_name(target):
            yield node.lineno, f"getattr({ast.unparse(target)}, {field.value!r})"


def check_untyped_param(file: SourceFile):
    for node in [*file.of(ast.FunctionDef), *file.of(ast.AsyncFunctionDef)]:
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None and _is_principal_name(ast.Name(id=arg.arg)) and _is_untyped(arg.annotation):
                yield arg.lineno, f"{arg.arg}: {ast.unparse(arg.annotation)}"
    for node in file.of(ast.AnnAssign):
        if isinstance(node.target, ast.Name) and _is_principal_name(node.target) and _is_untyped(node.annotation):
            yield node.lineno, f"{node.target.id}: {ast.unparse(node.annotation)}"


_FIX = (
    "Type it as agentflow_core.identity.principal.AuthenticatedPrincipal (or `| None`) and read fields as attributes; "
    "compare token_use through its predicates (is_runtime_session, is_internal_proxy, is_machine)."
)
_RATIONALE = (
    "Principal fields decide authorization. Read through getattr or an Any parameter, a renamed or mistyped field "
    "silently becomes None and the check fails open or closed without a type error."
)

RULES = [
    Rule(
        id="SEC-5/principal-getattr",
        title="authenticated principal field read through getattr",
        detector=Visitor(check_getattr),
        fixtures="sec_5_principal_getattr",
        scope=PRODUCTION,
        fix=_FIX,
        example="agentflow_core/execution/scoped_runtime.py:69",
        rationale=_RATIONALE,
    ),
    Rule(
        id="SEC-5/principal-any",
        title="authenticated principal typed as Any or object",
        detector=Visitor(check_untyped_param),
        fixtures="sec_5_principal_any",
        waiver_cases={
            "extension-api": (
                "a field of the public extension API (docs/guides/extensions/public-api.mdx), "
                "retyped only with an API change"
            ),
        },
        scope=PRODUCTION,
        fix=_FIX,
        example="agentflow_core/execution/scoped_runtime.py:69",
        rationale=_RATIONALE,
    ),
]
