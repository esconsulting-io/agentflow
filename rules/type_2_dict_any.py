"""TYPE-2/dict-any: public signatures in database, services and endpoints that take or return ``dict[str, Any]``.

Counted on the unparsed annotation text, one per ``dict[str, Any]`` / ``Dict[str, Any]`` it contains, so nested uses
(``list[dict[str, Any]]``, ``dict[str, Any] | None``, ``Optional[...]``, ``Callable[..., dict[str, Any]]``) count too.
Aliases such as ``JsonObject`` are not expanded: the rule reads the text the author wrote.

Public means the function and every enclosing class have no leading underscore; dunders (``__init__``) of a public
class are public too, because they are its constructor and protocol. Functions nested inside a function are private.
Parameters (``*args``/``**kwargs`` included) and the return annotation count. This is cq-types' counting definition
(the same numbers as their ``type2_count.py``), so the baseline and their burn-down report agree.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import re

from rules.engine.api import PRODUCTION, Rule, Scope, SourceFile, Visitor

_DICT_ANY = re.compile(r"\b(?:typing\.)?(?:dict|Dict)\[\s*str\s*,\s*(?:typing\.)?Any\s*\]")
_SCOPE_ROOTS = ("agentflow_core/database/**", "agentflow_core/services/**", "agentflow_core/app/endpoints/**")


def _public(name: str) -> bool:
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _annotation_text(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):  # a quoted forward reference
        return node.value
    return ast.unparse(node)


def _annotations(func: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.expr]:
    args = func.args
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs, *(a for a in (args.vararg, args.kwarg) if a)]
    yield from (param.annotation for param in params if param.annotation is not None)
    if func.returns is not None:
        yield func.returns


def _public_functions(body: list[ast.stmt]) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in body:
        if isinstance(node, ast.ClassDef) and _public(node.name):
            yield from _public_functions(node.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _public(node.name):
            yield node


def check(file: SourceFile):
    for func in _public_functions(file.tree.body):
        for annotation in _annotations(func):
            text = _annotation_text(annotation)
            for _ in _DICT_ANY.finditer(text):
                yield annotation.lineno, f"{func.name}: `{text}` in a public signature"


RULE = Rule(
    id="TYPE-2/dict-any",
    title="dict[str, Any] in a public database/service/endpoint signature",
    detector=Visitor(check),
    mode="block",
    scope=Scope(include=_SCOPE_ROOTS, exclude=PRODUCTION.exclude),
    fix=(
        "Give the shape a name: a Pydantic model or `TypedDict` for a known shape, a domain dataclass for a row, or "
        "a `JsonObject` alias (`Annotated[dict[str, Any], Field(strict=True)]`, as agentflow_core/goals/models.py:19 "
        "declares) for genuinely open JSON such as a stored payload or provider metadata. "
        "Private helpers (`_name`) are not counted, but prefer the same types there."
    ),
    example="agentflow_core/database/tenant_catalog.py:91",
    rationale=(
        "With `dict[str, Any]` a renamed or misspelt key still type-checks and turns into a `None` (or a dropped "
        "field) at runtime, on exactly the data paths where that loses data."
    ),
)
