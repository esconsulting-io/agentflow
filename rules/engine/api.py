"""What a rule file declares: one ``Rule`` (or a ``RULES`` list) built from these types.

A rule file is ``rules/<slug>.py``. It holds the rule's identity, scope, mode and detector, plus its fix advice. Its
examples live next to it in ``rules/fixtures/<slug>/bad/`` and ``good/``: the engine tests the detector against them
and the rulebook (``--explain`` and ``docs/engineering/rules.md``) prints them, so the examples cannot drift from what
is enforced. See ``docs/engineering/rules-engine.md`` for the design and ``docs/engineering/adding-a-rule.md`` for a
worked example.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
import re
from typing import TYPE_CHECKING, Literal, TypeAlias, TypeVar

if TYPE_CHECKING:
    from rules.engine.repo import Repo

NodeT = TypeVar("NodeT", bound=ast.AST)
Mode = Literal["block", "ratchet", "external"]
WaiverPolicy = Literal["counted", "none"]
StalePolicy = Literal["note", "error"]


@dataclass(frozen=True)
class Finding:
    """One violation. ``key`` is what the baseline counts; it defaults to ``path`` (per-file counts).

    Rules over things that are not files (a ``table.column``, an import-cycle member, a protected test ID) set ``key``
    to that thing and leave ``path``/``line`` pointing at the best source location, or empty.
    """

    rule: str
    path: str
    line: int
    message: str
    key: str = ""
    value: int | None = None  # metric rules only: the measured value (e.g. module length)

    @property
    def baseline_key(self) -> str:
        return self.key or self.path

    def location(self) -> str:
        if not self.path:
            return self.baseline_key
        return f"{self.path}:{self.line}" if self.line else self.path


# ------------------------------------------------------------------------------------------------- scope


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """``**`` spans directories, ``*`` stays inside one; a pattern without a wildcard also matches a directory."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    body = "".join(out)
    if not any(ch in pattern for ch in "*?"):
        body += "(?:/.*)?"
    return re.compile(body + r"\Z")


@dataclass(frozen=True)
class Scope:
    """Which repo-relative files a rule reads. Globs: ``app/**`` or ``app`` (a directory), ``**/tests/**``."""

    include: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    suffixes: tuple[str, ...] = (".py",)

    @cached_property
    def _include(self) -> tuple[re.Pattern[str], ...]:
        return tuple(_glob_to_regex(p) for p in self.include)

    @cached_property
    def _exclude(self) -> tuple[re.Pattern[str], ...]:
        return tuple(_glob_to_regex(p) for p in self.exclude)

    def matches(self, path: str) -> bool:
        if self.suffixes and not path.endswith(self.suffixes):
            return False
        return any(p.match(path) for p in self._include) and not any(p.match(path) for p in self._exclude)

    def roots(self) -> tuple[str, ...]:
        """The literal leading directories of the include globs: where the engine has to look."""
        roots = []
        for pattern in self.include:
            literal = []
            for part in pattern.split("/"):
                if any(ch in part for ch in "*?["):
                    break
                literal.append(part)
            roots.append("/".join(literal))
        return tuple(dict.fromkeys(roots))

    def but(self, *, exclude: Iterable[str] = (), include: Iterable[str] = ()) -> Scope:
        return Scope(tuple(self.include) + tuple(include), tuple(self.exclude) + tuple(exclude), self.suffixes)


# Production code: what ships and runs. Tests, migrations, scripts, benchmarks and examples are out of scope.
PRODUCTION = Scope(
    include=(
        "agentflow_core/**",
        "agents/**",
        "app/**",
        "artifacts/**",
        "config/**",
        "connection_providers/**",
        "content_packs/**",
        "framework/**",
        "tools/**",
        "main.py",
    ),
    exclude=("agentflow_core/migrations/**", "**/__pycache__/**", "**/.venv/**", "**/node_modules/**", "**/tests/**"),
)
TESTS = Scope(include=("tests/**",), exclude=("**/__pycache__/**",))
REPO = Scope(include=("**",), suffixes=())


# --------------------------------------------------------------------------------------------- detectors


@dataclass(frozen=True)
class SourceFile:
    """A parsed Python file shared by every per-file detector: the engine parses each file once."""

    path: str
    source: str

    @cached_property
    def tree(self) -> ast.Module:
        return ast.parse(self.source, filename=self.path)

    @cached_property
    def lines(self) -> list[str]:
        return self.source.splitlines()

    @cached_property
    def line_count(self) -> int:
        return self.source.count("\n") + (0 if self.source.endswith("\n") or not self.source else 1)

    @cached_property
    def nodes(self) -> list[ast.AST]:
        return list(ast.walk(self.tree))

    @cached_property
    def _by_type(self) -> dict[type, list[ast.AST]]:
        index: dict[type, list[ast.AST]] = {}
        for node in self.nodes:
            index.setdefault(type(node), []).append(node)
        return index

    def of(self, *types: type[NodeT]) -> Iterator[NodeT]:
        """Nodes of the given AST types, in ``ast.walk`` order within each type."""
        for kind in types:
            yield from self._by_type.get(kind, ())  # type: ignore[misc]


Hit: TypeAlias = "Finding | tuple[int, str]"


@dataclass(frozen=True)
class Ruff:
    """A ruff rule code (or prefix), run by the engine with ``--select`` over the rule's scope.

    Ruff's own ``# noqa: CODE`` silences a site; the engine then reads the comment: with the rule's reason tag
    (``# noqa: S608  # QRY-5: <why>``) it is a waiver, without it the site still counts as a violation.
    ``config`` adds ``--config`` overrides (``lint.mccabe.max-complexity=25``).
    """

    code: str
    config: tuple[str, ...] = ()


@dataclass(frozen=True)
class AstGrep:
    """An ast-grep structural rule over Python (https://ast-grep.github.io/reference/rule.html).

    ``rule`` is the ast-grep rule object, e.g. ``{"pattern": "HTTPException($$$, detail=str($E))"}`` or a composite
    with ``all``/``any``/``not``/``inside``/``has``. ``message`` may use ``$NAME`` metavariables from the match.
    """

    rule: dict
    message: str = ""
    constraints: dict | None = None


@dataclass(frozen=True)
class Visitor:
    """A per-file Python check: ``check(file: SourceFile)`` yields ``(line, message)`` or ``Finding`` objects."""

    check: Callable[[SourceFile], Iterable[Hit]]


@dataclass(frozen=True)
class Script:
    """A whole-repo check (import graphs, ORM metadata, migrations, registries): ``run(repo)`` yields ``Finding``s.

    Use it when one file is not enough to decide. Findings may key on things that are not files.
    """

    run: Callable[[Repo], Iterable[Finding]]


@dataclass(frozen=True)
class External:
    """A dynamic check that runs as its own CI job (cold imports, load budgets). The engine lists and explains it,
    and ``af_rules.py --rule ID`` runs ``command``; the ``rules`` job does not."""

    job: str
    command: str
    baseline: str = ""  # where that job keeps its budget or known failures, if anywhere


Detector: TypeAlias = "Ruff | AstGrep | Visitor | Script | External"


# -------------------------------------------------------------------------------------------------- rule


@dataclass(frozen=True)
class Rule:
    """One enforced rule.

    - ``id``: ``<RULEBOOK-ID>/<slug>``, e.g. ``ERR-4/exception-text``. ``rulebook`` is the anchor (``ERR-4``).
    - ``mode``: ``block`` (no violations allowed), ``ratchet`` (per-key counts in the baseline, shrink-only) or
      ``external`` (its own CI job; see ``External``).
    - ``metric``: for a ratchet over a measured value (module length) instead of a count; a key passes while its value
      is at most ``max(baseline, metric)``.
    - ``waiver_cases``: the cases in which this rule allows a waiver, ``{"case-slug": "when it applies"}``. A waiver
      that names one (``# allow[ID:case]: reason``; ruff: ``# noqa: CODE  # TAG[case]: reason``) is allowed and is not
      debt. Any other reasoned waiver is debt: counted in the shrink-only ``<id>-waived`` twin while the rule is a
      ratchet, and a violation once it blocks. The target for every rule is count 0, no debt waivers, ``block``.
    - ``waivers``: ``counted`` (default) counts debt waivers as above; ``none`` accepts no waiver at all.
    - ``waiver_tag``: the reason tag a ruff waiver must carry; defaults to the rulebook ID (``# QRY-5: <why>``).
    - ``fixtures``: the slug of ``rules/fixtures/<slug>/``; defaults to the rule file's name.
    - ``stale``: what a ratchet does when a baselined key's count fell. ``note`` (default) passes and suggests
      ``make rules-update``; ``error`` fails until the update records it, so a removed edge or pair cannot be
      reintroduced on the room it left (import contracts, where one baseline entry is one allowed dependency).
    """

    id: str
    title: str
    detector: Detector
    mode: Mode = "block"
    scope: Scope = PRODUCTION
    fix: str = ""
    example: str = ""
    rationale: str = ""
    metric: int | None = None
    waivers: WaiverPolicy = "counted"
    waiver_cases: dict[str, str] = field(default_factory=dict, compare=False)
    waiver_tag: str = ""
    fixtures: str = ""
    stale: StalePolicy = "note"
    source: str = field(default="", compare=False)  # set by the loader: the rule file

    @property
    def rulebook(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def tag(self) -> str:
        return self.waiver_tag or self.rulebook

    @property
    def waived_id(self) -> str:
        return f"{self.id}{WAIVED_SUFFIX}"

    @property
    def counts_waivers(self) -> bool:
        return self.mode == "ratchet" and self.waivers == "counted" and self.metric is None

    @property
    def allowed_id(self) -> str:
        return f"{self.id}{ALLOWED_SUFFIX}"

    @property
    def per_file(self) -> bool:
        return isinstance(self.detector, (Ruff, AstGrep, Visitor))


WAIVED_SUFFIX = "-waived"
ALLOWED_SUFFIX = "-allowed"  # reporting only: waivers that name a case the rule declares; never baselined


def waived_companion(rule: Rule) -> Rule:
    """The shrink-only count of reasoned waivers for ``rule``: it grows only by converting a counted violation."""
    code = rule.detector.code if isinstance(rule.detector, Ruff) else rule.id
    form = (
        f"`# noqa: {code}  # {rule.tag}[<case>]: <why this site is safe>`"
        if isinstance(rule.detector, Ruff)
        else f"`# allow[{rule.id}:<case>]: <why this site is safe>`"
    )
    return Rule(
        id=rule.waived_id,
        title=f"reasoned waiver of {rule.id}",
        detector=rule.detector,
        mode="ratchet",
        scope=rule.scope,
        fix=(
            f"A waiver without an allowed case is debt. Fix the site for {rule.id}, or, if the rule declares a "
            f"case that fits, name it: {form}. This count only shrinks."
        ),
        example=rule.example,
        waivers="none",
        fixtures=rule.fixtures,
        source=rule.source,
    )
