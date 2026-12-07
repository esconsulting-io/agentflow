"""Shrink-only code-quality ratchet: per-rule, per-file violation counts may only go down.

Each rule counts violations per file in production code. ``verification/ratchet_baseline.json``
records today's counts. A file may stay at or below its count; a file without an entry may have
none. Fixing violations never fails the check; ``--update`` then lowers the baseline to lock the
gain in. Nothing but ``--regenerate`` (owner-only, run just before merging a baseline change) can
raise a count, with two exceptions that move a violation without adding one, and ``--update`` records both:

- a ``<rule>-waived`` count may rise by as much as its base rule fell in the same file, so turning a counted
  violation into a reasoned waiver passes;
- a file this branch adds (or renames into place) may hold a rule's violations up to the amount that rule fell in the
  other files this branch changes, so moving existing code into a new sibling module (a split or a cycle break)
  passes. The new file draws only on drops in this diff, never on stale baseline headroom, so the repo total cannot
  rise.

    python scripts/check_ratchet.py                      # check the whole tree (CI, pre-commit)
    python scripts/check_ratchet.py --report             # current counts per rule and directory
    python scripts/check_ratchet.py --rule QRY-5/S608 --paths framework/services
    python scripts/check_ratchet.py --update             # lower counts after fixes
    python scripts/check_ratchet.py --hook               # Claude Code PostToolUse hook (stdin JSON)
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "ratchet_baseline.json"

# Production code only. Tests, migrations, scripts, benchmarks and examples are out of scope.
SCOPE = (
    "agents",
    "app",
    "artifacts",
    "config",
    "connection_providers",
    "content_packs",
    "framework",
    "tools",
    "main.py",
)
_SKIP_PARTS = frozenset({"__pycache__", ".venv", "node_modules", "tests"})

MAX_COMPLEXITY = 25
MAX_FUNCTION_LINES = 150
MAX_MODULE_LINES = 2000

# CFG-1: the only places allowed to read process environment.
_ENV_ACCESS_ALLOWED = ("config/", "framework/tenant_discovery.py")

# ORG-1/module-size: the ORM schema mirror grows with every table, column and index the migrations add, and the
# schema-drift gate requires it to declare them all, so its size is not a design smell to ratchet.
_MODULE_SIZE_EXEMPT = frozenset({"framework/database/migration_models.py"})


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    fix: str
    example: str
    ruff_select: str | None = None
    # A metric rule baselines one number per file (e.g. module length) instead of a violation count.
    metric: bool = False


RULES: dict[str, Rule] = {
    rule.id: rule
    for rule in (
        Rule(
            "QRY-5/S608",
            "SQL text built from runtime values",
            "Make every runtime value a bind parameter (text(...) with :name params). Interpolate identifiers "
            "only from a closed allowlist checked at the site. A true false positive (module constant) gets "
            "`# noqa: S608  # QRY-5: <reason>`.",
            "framework/knowledge/vectordb/pgvector_db.py:135",
            ruff_select="S608",
        ),
        Rule(
            "ORG-1/C901",
            f"function cyclomatic complexity over {MAX_COMPLEXITY}",
            "Split the function into named helpers (one decision per helper) until complexity is at most "
            f"{MAX_COMPLEXITY}. Behaviour-preserving; add a characterization test first if none covers it.",
            "framework/tenant_discovery.py:130",
            ruff_select="C901",
        ),
        Rule(
            "ORG-1/function-length",
            f"function body longer than {MAX_FUNCTION_LINES} lines",
            f"Extract cohesive steps into named helpers until the body is at most {MAX_FUNCTION_LINES} lines. The "
            "signature, decorators and docstring do not count.",
            "framework/tenant_discovery.py:130",
        ),
        Rule(
            "ORG-1/module-size",
            f"module longer than {MAX_MODULE_LINES} lines",
            f"A module over {MAX_MODULE_LINES} lines may only shrink. Move a cohesive group of functions or "
            "classes into a sibling module instead of adding to this one.",
            "framework/knowledge/internals/concurrency.py:1",
            metric=True,
        ),
        Rule(
            "LAYER-1/PLC0415",
            "import inside a function",
            "Move the import to module top. Type-only use goes under `if TYPE_CHECKING:`. A cycle inside your "
            "area is restructured. A cycle crossing areas, or a deliberate lazy import of a heavy optional "
            "dependency, keeps `# noqa: PLC0415  # LAYER-1: <reason>`.",
            "framework/agents/identity.py:1",
            ruff_select="PLC0415",
        ),
        Rule(
            "ASYNC-1/ASYNC",
            "blocking call in async code",
            "Keep the event loop free: `await asyncio.to_thread(...)` for blocking file/SDK work, async clients "
            "for network I/O, `asyncio.sleep` instead of `time.sleep`.",
            "framework/knowledge/upload_staging.py:440",
            ruff_select="ASYNC",
        ),
        Rule(
            "ASYNC-3/create-task",
            "unowned asyncio task",
            "Detached work goes through `fire_and_forget(coro, description=...)` "
            "(framework.utils.async_tasks); sibling lifetimes use `asyncio.TaskGroup`; otherwise keep and await "
            "the task.",
            "framework/llm/litellm_service.py:1616",
        ),
        Rule(
            "CFG-1/env-access",
            "process environment read outside config/",
            "Read the environment only through config/: a typed `settings` field for startup configuration, or "
            "an `EnvVar` declared with a description in config/environment.py (`envvars.NAME.get()`, read at call "
            "time). Data-chosen names use `envvars.read_env(name)`; whole-environment forwarding uses "
            "`envvars.process_environment()`. Tenant scope goes through framework.tenant_discovery.resolve_tenants().",
            "config/environment.py:25",
        ),
        *(
            Rule(
                f"{rule_id}-waived",
                f"reasoned `# noqa: {code}` waiver",
                f"A waiver is not a fix. Prefer the real fix for {rule_id}. A -waived count grows only by converting "
                f"a counted {rule_id} violation in the same file. Each "
                f"waiver names the site's own reason: `# noqa: {code}  # {tag}: <why this site is safe>`.",
                "app/endpoints/usage.py:1",
            )
            for rule_id, code, tag in (
                ("QRY-5/S608", "S608", "QRY-5"),
                ("ORG-1/C901", "C901", "ORG-1"),
                ("LAYER-1/PLC0415", "PLC0415", "LAYER-1"),
                ("ASYNC-1/ASYNC", "ASYNC", "ASYNC-1"),
            )
        ),
        Rule(
            "STRM-1/streaming-response",
            "StreamingResponse built outside framework/streaming/response.py",
            "Return `create_sse_response(...)` from framework.streaming.response: it holds the SSE slot lease, "
            "sets the headers and picks an explicit disconnect mode.",
            "framework/streaming/response.py:92",
        ),
        Rule(
            "DATA-6/table",
            "SQLAlchemy Table declared outside the model files",
            "Declare the table once, as a mapped class in framework/database/migration_models.py (or in "
            "sql_managed_schema.py for SQL-managed tables), and import it from there.",
            "framework/database/sql_managed_schema.py:11",
        ),
        Rule(
            "ERR-2/error-frame",
            'hand-built {"type": "error"} stream frame',
            "Build error frames with `create_error_event(...)` in framework/streaming/event_json.py so live, replayed "
            "and saved frames share one redacted, public shape.",
            "framework/streaming/event_json.py:230",
        ),
        Rule(
            "CONN-2/redis-incr",
            "Redis INCR outside a pipeline",
            "Create the counter and its TTL atomically: `pipeline.incr(key).expire(key, ttl)` in one "
            "transaction (or a registered Lua script). A bare INCR leaves a key without TTL if the process dies.",
            "framework/memory/sleep_time.py:469",
        ),
        Rule(
            "CONN-2/redis-eval",
            "inline Redis EVAL",
            "Register Lua once with `redis.register_script(SCRIPT)` at module level and call the returned "
            "script object; it uses EVALSHA and reloads on NOSCRIPT.",
            "framework/utils/rate_limit.py:16",
        ),
        Rule(
            "CONN-2/redis-client",
            "Redis client or pool built outside the factories",
            "Get the client from framework.utils.redis_pool (bounded pool, socket timeouts). Only "
            "framework/budget/ builds its own dedicated pools.",
            "framework/utils/redis_pool.py:74",
        ),
        Rule(
            "CONN-3/http-client",
            "HTTP or AWS client built outside a factory",
            "Get the client from a factory that sets timeouts, limits and lifetime: "
            "framework.llm.http_client for httpx, framework.llm.providers.bedrock_identity for boto3. Do not "
            "construct httpx.AsyncClient/httpx.Client, aiohttp.ClientSession or boto3.client/resource per call.",
            "framework/llm/http_client.py:164",
        ),
        Rule(
            "ASYNC-1/asyncio-run",
            "asyncio.run outside a process entrypoint",
            "Library code is called from a running loop: make the function async and await it. Only process "
            "entrypoints (tenant_provisioning*.py, parser_worker.py) start an event loop.",
            "framework/database/tenant_provisioning_jobs.py:187",
        ),
        Rule(
            "OBS-1/log-and-reraise",
            "except block logs at ERROR and re-raises",
            "Log an exception once, where it is handled. Code that re-raises adds context to the exception "
            "(`raise DomainError(...) from exc`, or `exc.add_note(...)`) instead of logging; the handler that "
            "finally catches it logs it with the traceback.",
            "framework/database/postgresql.py:724",
        ),
        Rule(
            "OBS-2/warning-event",
            "warning-or-above log call without event=",
            'Give the call a stable dotted event name and put identifiers in data=: `logger.warning("Tenant '
            'poll timed out", event="scheduler.poll.timeout", data={"tenant": name})`.',
            "app/endpoints/llm.py:400",
        ),
        Rule(
            "OBS-2/stdlib-logger",
            "stdlib logging.getLogger outside framework/logging",
            "Use `get_logger()` from framework.logging.enhanced_logger: a stdlib logger skips the JSON and "
            "redaction formatter. Only framework/logging (and the uvicorn access filter in app/asgi.py) configures "
            "stdlib loggers.",
            "framework/agents/database_registry.py:50",
        ),
        Rule(
            "CFG-1/settings-module-import",
            "`from config import settings` imports the settings module",
            "Import the validated object: `from config.settings import settings`, then read `settings.NAME`. The "
            "module also holds import-time constants that bypass validation and test overrides. "
            "`from config import environment as envvars` stays the accessor for EnvVar reads.",
            "framework/cancellation.py:29",
        ),
        Rule(
            "ERR-5/broad-catch-4xx",
            "broad except turns any failure into a 4xx",
            "Catch the specific exceptions that mean the client is wrong and map only those to 4xx. An outage or "
            "bug behind a broad catch is a 503 (or re-raised), never 401/403/404: a 401 makes clients "
            "re-authenticate in a loop.",
            "app/middleware/auth0_middleware.py:606",
        ),
        Rule(
            "ERR-5/broad-catch-no-traceback",
            "broad except that neither re-raises nor logs a traceback",
            "A broad handler re-raises (`raise ... from exc`) or logs with the traceback: `logger.exception(...)` "
            "or `exc_info=True`. Keep the `# noqa: BLE001  — <reason>` on the except line.",
            "framework/observability/metrics.py:78",
        ),
        Rule(
            "ERR-1/HTTPException",
            "new HTTPException (gate only; converting existing sites is deferred)",
            "Do not add HTTPException. Raise `ApiError(status_code, code, message, details)` from "
            "app.api_errors. Existing sites stay until the error-code registry lands.",
            "app/api_errors.py:58",
        ),
    )
}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str


# --------------------------------------------------------------------------------------------- files


def _in_scope(relative: str) -> bool:
    parts = relative.split("/")
    return relative.endswith(".py") and parts[0] in SCOPE and not _SKIP_PARTS.intersection(parts)


def scoped_files(paths: list[str] | None = None) -> list[str]:
    if paths:
        result = []
        for raw in paths:
            path = (_ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
            try:
                relative = path.relative_to(_ROOT).as_posix()
            except ValueError:
                continue
            if path.is_dir():
                result.extend(
                    p.relative_to(_ROOT).as_posix()
                    for p in sorted(path.rglob("*.py"))
                    if _in_scope(p.relative_to(_ROOT).as_posix())
                )
            elif path.is_file() and _in_scope(relative):
                result.append(relative)
        return sorted(set(result))
    result = []
    for top in SCOPE:
        target = _ROOT / top
        if target.is_file():
            result.append(top)
        elif target.is_dir():
            result.extend(p.relative_to(_ROOT).as_posix() for p in sorted(target.rglob("*.py")))
    return [path for path in result if _in_scope(path)]


# ---------------------------------------------------------------------------------------------- ruff


def _ruff_command() -> list[str] | None:
    explicit = os.environ.get("RUFF")
    if explicit:
        return [explicit]
    venv_ruff = _ROOT / ".venv" / "bin" / "ruff"
    if venv_ruff.exists():
        return [str(venv_ruff)]
    found = shutil.which("ruff")
    if found:
        return [found]
    try:
        import ruff  # noqa: F401, PLC0415 - optional: only to learn whether `python -m ruff` works

        return [sys.executable, "-m", "ruff"]
    except ImportError:
        return None


def ruff_violations(files: list[str], rules: list[Rule]) -> list[Violation]:
    selected = {rule.ruff_select: rule for rule in rules if rule.ruff_select}
    if not selected or not files:
        return []
    command = _ruff_command()
    if command is None:
        raise SystemExit("ruff is not installed; run `uv sync` or set RUFF=/path/to/ruff")
    result = subprocess.run(
        [
            *command,
            "check",
            "--no-fix",
            "--exit-zero",
            "--output-format=json",
            "--select",
            ",".join(selected),
            "--config",
            f"lint.mccabe.max-complexity={MAX_COMPLEXITY}",
            *files,
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"ruff failed ({result.returncode}):\n{result.stderr}")
    violations = []
    for item in json.loads(result.stdout or "[]"):
        code = item["code"] or ""
        rule = selected.get(code) or next((r for prefix, r in selected.items() if code.startswith(prefix)), None)
        if rule is None:
            continue
        relative = Path(item["filename"]).resolve().relative_to(_ROOT).as_posix()
        violations.append(Violation(rule.id, relative, item["location"]["row"], f"{code} {item['message']}"))
    return violations


# ----------------------------------------------------------------------------------------------- AST


def _is_os_attr(node: ast.AST, names: frozenset[str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr in names
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


_ENV_NAMES = frozenset({"environ", "getenv", "environb", "getenvb", "putenv", "unsetenv"})
_TASK_FACTORIES = frozenset({"create_task", "ensure_future"})


def _task_receiver_is_unowned(func: ast.Attribute) -> bool:
    receiver = func.value
    if isinstance(receiver, ast.Name):
        return receiver.id == "asyncio" or "loop" in receiver.id.lower()
    if isinstance(receiver, ast.Call):  # asyncio.get_running_loop().create_task(...)
        inner = receiver.func
        name = inner.attr if isinstance(inner, ast.Attribute) else getattr(inner, "id", "")
        return "loop" in name
    if isinstance(receiver, ast.Attribute):
        return "loop" in receiver.attr.lower()
    return False


# Single-site rules (roadmap A4): construction confined to the owning module.
_STREAMING_RESPONSE_OWNER = "framework/streaming/response.py"
_TABLE_OWNERS = frozenset({"framework/database/migration_models.py", "framework/database/sql_managed_schema.py"})
_ERROR_FRAME_OWNER = "framework/streaming/event_json.py"
_REDIS_CLIENT_OWNERS = ("framework/utils/redis_pool.py", "framework/budget/")
# CONN-3: (module, constructor) pairs that open a network client. Type annotations are not counted, only calls.
_HTTP_CLIENT_CONSTRUCTORS = frozenset(
    {("httpx", "AsyncClient"), ("httpx", "Client"), ("aiohttp", "ClientSession"), ("boto3", "client")}
    | {("boto3", "resource")}
)
_HTTP_CLIENT_OWNERS = ("framework/llm/http_client.py", "framework/llm/providers/bedrock_identity.py")
# OBS-1/OBS-2: the levels that need event=, and who may configure stdlib loggers.
_ERROR_LEVELS = frozenset({"error", "exception", "critical"})
_EVENT_LEVELS = _ERROR_LEVELS | {"warning", "warn"}
_STDLIB_LOGGER_OWNERS = ("framework/logging/", "app/asgi.py")
_REDIS_CLIENT_CLASSES = frozenset({"Redis", "StrictRedis", "ConnectionPool", "BlockingConnectionPool"})
# ERR-5: what a broad handler catches, and which raised errors carry an HTTP status.
_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
_STATUS_ERRORS = frozenset({"HTTPException", "ApiError"})


def _is_broad_handler(handler: ast.ExceptHandler) -> bool:
    caught = handler.type
    if caught is None:
        return True
    names = caught.elts if isinstance(caught, ast.Tuple) else [caught]
    return any(_call_name(name) in _BROAD_EXCEPTIONS for name in names)


def _client_error_status(call: ast.Call) -> bool:
    """``HTTPException(403, ...)``, ``ApiError(status_code=401, ...)``, ``status.HTTP_404_NOT_FOUND``: a 4xx."""
    status = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "status_code"), None)
    if isinstance(status, ast.Constant) and isinstance(status.value, int):
        return 400 <= status.value < 500
    return isinstance(status, ast.Attribute) and status.attr.startswith("HTTP_4")


def broad_catch_violations(relative: str, handler: ast.ExceptHandler, wanted: set[str]) -> list[Violation]:
    if not _is_broad_handler(handler):
        return []
    found: list[Violation] = []
    nodes = [node for statement in handler.body for node in ast.walk(statement)]
    raises = [node for node in nodes if isinstance(node, ast.Raise)]
    if "ERR-5/broad-catch-4xx" in wanted:
        found.extend(
            Violation(
                "ERR-5/broad-catch-4xx", relative, node.lineno, f"{ast.unparse(node.exc.func)}(4xx) from a broad except"
            )
            for node in raises
            if isinstance(node.exc, ast.Call)
            and _call_name(node.exc.func) in _STATUS_ERRORS
            and _client_error_status(node.exc)
        )
    traceback_logged = any(
        isinstance(node, ast.Call)
        and (
            _call_name(node.func) == "exception"
            or any(
                k.arg == "exc_info" and not (isinstance(k.value, ast.Constant) and not k.value.value)
                for k in node.keywords
            )
        )
        for node in nodes
    )
    if "ERR-5/broad-catch-no-traceback" in wanted and not raises and not traceback_logged:
        found.append(Violation("ERR-5/broad-catch-no-traceback", relative, handler.lineno, "no raise, no traceback"))
    return found


_ASYNCIO_RUN_OWNERS = ("framework/database/tenant_provisioning", "framework/document_parsing/parser_worker.py")


def _call_name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _receiver(func: ast.expr) -> str:
    return ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""


def _is_error_frame(node: ast.Dict) -> bool:
    return any(
        isinstance(key, ast.Constant)
        and key.value == "type"
        and isinstance(value, ast.Constant)
        and value.value == "error"
        for key, value in zip(node.keys, node.values, strict=True)
    )


def single_site_violations(
    relative: str, node: ast.AST, wanted: set[str], table_names: set[str], client_names: frozenset[str] = frozenset()
) -> list[Violation]:
    found: list[Violation] = []
    if isinstance(node, ast.Dict):
        if "ERR-2/error-frame" in wanted and relative != _ERROR_FRAME_OWNER and _is_error_frame(node):
            found.append(Violation("ERR-2/error-frame", relative, node.lineno, '{"type": "error", ...}'))
        return found
    if not isinstance(node, ast.Call):
        return found
    func, name, receiver = node.func, _call_name(node.func), _receiver(node.func)

    def add(rule_id: str) -> None:
        if rule_id in wanted:
            found.append(Violation(rule_id, relative, node.lineno, f"{ast.unparse(func)}(...)"))

    if name == "StreamingResponse" and relative != _STREAMING_RESPONSE_OWNER:
        add("STRM-1/streaming-response")
    is_sa_table = (name == "Table" and receiver in {"sa", "sqlalchemy"}) or (
        isinstance(func, ast.Name) and func.id in table_names
    )
    if is_sa_table and relative not in _TABLE_OWNERS:
        add("DATA-6/table")
    if name in {"incr", "incrby"} and receiver and "pipe" not in receiver.lower():
        add("CONN-2/redis-incr")
    if name in {"eval", "evalsha"} and len(node.args) >= 2:  # (script, numkeys, ...): not model.eval()
        add("CONN-2/redis-eval")
    is_redis_client = name in _REDIS_CLIENT_CLASSES or (name == "from_url" and "redis" in receiver.lower())
    if is_redis_client and not relative.startswith(_REDIS_CLIENT_OWNERS):
        add("CONN-2/redis-client")
    if name == "run" and receiver == "asyncio" and not relative.startswith(_ASYNCIO_RUN_OWNERS):
        add("ASYNC-1/asyncio-run")
    is_http_client = (receiver, name) in _HTTP_CLIENT_CONSTRUCTORS or (
        isinstance(func, ast.Name) and func.id in client_names
    )
    if is_http_client and relative not in _HTTP_CLIENT_OWNERS:
        add("CONN-3/http-client")
    if _is_log_call(func, _EVENT_LEVELS) and not any(keyword.arg == "event" for keyword in node.keywords):
        add("OBS-2/warning-event")
    if name == "getLogger" and receiver in {"logging", ""} and not relative.startswith(_STDLIB_LOGGER_OWNERS):
        add("OBS-2/stdlib-logger")
    return found


def _is_log_call(func: ast.expr, levels: frozenset[str]) -> bool:
    """``logger.error(...)``, ``self.logger.warning(...)``: a level method on a receiver named like a logger."""
    if not isinstance(func, ast.Attribute) or func.attr not in levels:
        return False
    receiver = func.value.attr if isinstance(func.value, ast.Attribute) else getattr(func.value, "id", "")
    return receiver.lower().endswith(("logger", "log")) or receiver == "logging"


def log_and_reraise_sites(handler: ast.ExceptHandler) -> list[int]:
    """Lines of ERROR-level log statements followed, within two statements, by a bare ``raise``."""
    body = handler.body
    sites: list[int] = []
    for index, statement in enumerate(body):
        is_log = (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and _is_log_call(statement.value.func, _ERROR_LEVELS)
        )
        following = body[index + 1 : index + 3]
        if is_log and any(isinstance(item, ast.Raise) and item.exc is None for item in following):
            sites.append(statement.lineno)
    return sites


# Waivers: a noqa comment for a ratcheted ruff code silences ruff, so the ratchet counts it here instead. Without the
# rule-ID reason it counts as a violation of the rule itself; with it, as that rule's shrink-only waiver count.
_WAIVED_CODES = (("S608", "QRY-5/S608", "QRY-5"), ("C901", "ORG-1/C901", "ORG-1"))
_WAIVED_CODES += (("PLC0415", "LAYER-1/PLC0415", "LAYER-1"), ("ASYNC", "ASYNC-1/ASYNC", "ASYNC-1"))
_NOQA = re.compile(r"#\s*noqa:\s*(?P<codes>[A-Z]+[0-9]*(?:\s*,\s*[A-Z]+[0-9]*)*)(?P<rest>.*)$")


def waiver_violations(relative: str, source: str, wanted: set[str]) -> list[Violation]:
    found: list[Violation] = []
    for number, line in enumerate(source.splitlines(), start=1):
        match = _NOQA.search(line)
        if match is None:
            continue
        codes = [code.strip() for code in match.group("codes").split(",")]
        for prefix, rule_id, tag in _WAIVED_CODES:
            waived = [code for code in codes if code.startswith(prefix)]
            if not waived:
                continue
            reasoned = re.search(rf"#\s*{re.escape(tag)}:\s*\S", match.group("rest")) is not None
            target = f"{rule_id}-waived" if reasoned else rule_id
            if target in wanted:
                note = "waived with reason" if reasoned else f"noqa {', '.join(waived)} without a `{tag}:` reason"
                found.append(Violation(target, relative, number, note))
    return found


def function_body_lines(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Lines from the first statement after the docstring to the end of the body (ORG-1/function-length)."""
    body = node.body
    if (
        len(body) > 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    first = body[0]
    start = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
    return (node.end_lineno or first.lineno) - start + 1


def ast_violations(relative: str, source: str, rules: list[Rule]) -> list[Violation]:
    wanted = {rule.id for rule in rules}
    violations: list[Violation] = []
    lines = source.count("\n") + (0 if source.endswith("\n") or not source else 1)
    if "ORG-1/module-size" in wanted and lines > MAX_MODULE_LINES and relative not in _MODULE_SIZE_EXEMPT:
        violations.append(Violation("ORG-1/module-size", relative, 1, f"module has {lines} lines"))
    try:
        tree = ast.parse(source, filename=relative)
    except SyntaxError as exc:
        return [*violations, Violation("syntax", relative, exc.lineno or 1, f"cannot parse: {exc.msg}")]

    check_env = "CFG-1/env-access" in wanted and not relative.startswith(_ENV_ACCESS_ALLOWED)
    os_imported_names: set[str] = set()
    if check_env:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                os_imported_names.update(alias.asname or alias.name for alias in node.names if alias.name in _ENV_NAMES)

    # `from sqlalchemy import Table [as T]` makes a bare `Table(...)` a schema declaration.
    table_names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy")
        for alias in node.names
        if alias.name == "Table"
    }
    # `from httpx import AsyncClient [as C]` makes a bare `C(...)` a client construction.
    client_names = frozenset(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if (node.module, alias.name) in _HTTP_CLIENT_CONSTRUCTORS
    )
    for node in ast.walk(tree):
        violations.extend(single_site_violations(relative, node, wanted, table_names, client_names))
        if "OBS-1/log-and-reraise" in wanted and isinstance(node, ast.ExceptHandler):
            violations.extend(
                Violation("OBS-1/log-and-reraise", relative, line, "logs at ERROR, then bare raise")
                for line in log_and_reraise_sites(node)
            )
        if (
            "CFG-1/settings-module-import" in wanted
            and isinstance(node, ast.ImportFrom)
            and node.module == "config"
            and node.level == 0
            and any(alias.name == "settings" for alias in node.names)
        ):
            violations.append(
                Violation("CFG-1/settings-module-import", relative, node.lineno, "from config import settings")
            )
        if isinstance(node, ast.ExceptHandler):
            violations.extend(broad_catch_violations(relative, node, wanted))
        if "ORG-1/function-length" in wanted and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            length = function_body_lines(node)
            if length > MAX_FUNCTION_LINES:
                violations.append(
                    Violation("ORG-1/function-length", relative, node.lineno, f"{node.name}() is {length} lines")
                )
        if check_env:
            if _is_os_attr(node, _ENV_NAMES):
                violations.append(Violation("CFG-1/env-access", relative, node.lineno, f"os.{node.attr}"))
            elif isinstance(node, ast.Name) and node.id in os_imported_names and isinstance(node.ctx, ast.Load):
                violations.append(Violation("CFG-1/env-access", relative, node.lineno, f"{node.id} (from os)"))
        if isinstance(node, ast.Call):
            func = node.func
            if "ERR-1/HTTPException" in wanted:
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name == "HTTPException":
                    violations.append(Violation("ERR-1/HTTPException", relative, node.lineno, "HTTPException(...)"))
        # ASYNC-3 counts only a discarded task: an expression statement. An assigned task already has an owner.
        if "ASYNC-3/create-task" in wanted and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Attribute) and func.attr in _TASK_FACTORIES and _task_receiver_is_unowned(func):
                violations.append(
                    Violation("ASYNC-3/create-task", relative, node.lineno, f"{ast.unparse(func)}(...) discarded")
                )
    return violations


def collect(files: list[str], rules: list[Rule]) -> list[Violation]:
    violations = ruff_violations(files, rules)
    ast_rules = [rule for rule in rules if not rule.ruff_select]
    waiver_ids = {rule.id for rule in rules} & {
        rule_id + suffix for _, rule_id, _ in _WAIVED_CODES for suffix in ("", "-waived")
    }
    if ast_rules or waiver_ids:
        # File opens dominate on slow volumes, so overlap them; parsing stays on this thread.
        with ThreadPoolExecutor(max_workers=16) as pool:
            sources = pool.map(lambda relative: (_ROOT / relative).read_text(encoding="utf-8"), files)
            for relative, source in zip(files, sources, strict=True):
                if ast_rules:
                    violations.extend(ast_violations(relative, source, ast_rules))
                if waiver_ids:
                    violations.extend(waiver_violations(relative, source, waiver_ids))
    return violations


def measure(violations: list[Violation]) -> dict[str, dict[str, int]]:
    """Per rule, per file: the violation count, or the measured value for metric rules."""
    counts: dict[str, dict[str, int]] = defaultdict(dict)
    for violation in violations:
        rule = RULES.get(violation.rule)
        if rule is not None and rule.metric:
            counts[rule.id][violation.path] = int(violation.message.split()[2])
    for (rule_id, path), count in Counter(
        (v.rule, v.path) for v in violations if v.rule in RULES and not RULES[v.rule].metric
    ).items():
        counts[rule_id][path] = count
    return counts


# ------------------------------------------------------------------------------------------ baseline


def load_baseline() -> dict[str, dict[str, int]]:
    if not BASELINE_PATH.exists():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["rules"]


def write_baseline(rules: dict[str, dict[str, int]]) -> None:
    payload = {
        "_comment": (
            "Shrink-only code-quality ratchet (scripts/check_ratchet.py). Counts may only go down: run "
            "`python scripts/check_ratchet.py --update` after fixing violations. Never raise a count by hand."
        ),
        "limits": {
            "max_complexity": MAX_COMPLEXITY,
            "max_function_lines": MAX_FUNCTION_LINES,
            "max_module_lines": MAX_MODULE_LINES,
        },
        "rules": {rule_id: dict(sorted(rules.get(rule_id, {}).items())) for rule_id in RULES},
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


WAIVED_SUFFIX = "-waived"


def waiver_credit(
    rule_id: str, baseline: dict[str, dict[str, int]], current: dict[str, dict[str, int]], path: str
) -> int:
    """How far the base rule dropped below its baseline in ``path``: the room a ``-waived`` count gains.

    Turning an existing violation into a reasoned waiver keeps (base + waived) constant and passes; a new waiver on
    new code raises the sum and fails.
    """
    if not rule_id.endswith(WAIVED_SUFFIX):
        return 0
    base_id = rule_id.removesuffix(WAIVED_SUFFIX)
    return max(0, baseline.get(base_id, {}).get(path, 0) - current.get(base_id, {}).get(path, 0))


@dataclass(frozen=True)
class BranchFiles:
    """In-scope files this branch changes against its merge base: ``new`` ones it adds or renames into place, and
    ``other`` ones it modifies, deletes or renames away."""

    new: frozenset[str] = frozenset()
    other: frozenset[str] = frozenset()


def _drop(rule_id: str, baseline: dict[str, dict[str, int]], current: dict[str, dict[str, int]], path: str) -> int:
    """How far ``rule_id`` fell below its baseline in ``path``, less what that file spent on its own waivers."""
    drop = max(0, baseline.get(rule_id, {}).get(path, 0) - current.get(rule_id, {}).get(path, 0))
    waived_id = rule_id + WAIVED_SUFFIX
    if waived_id in RULES:
        waived_rise = current.get(waived_id, {}).get(path, 0) - baseline.get(waived_id, {}).get(path, 0)
        drop -= min(drop, max(0, waived_rise))
    return drop


def move_credit(
    rules: list[Rule], baseline: dict[str, dict[str, int]], current: dict[str, dict[str, int]], branch: BranchFiles
) -> dict[str, dict[str, int]]:
    """Per rule, the extra count each new file may hold: the rule's drop in the branch's other files, handed to the
    new files in path order. Their combined credit never exceeds that drop, so the repo total for the rule cannot
    rise."""
    credit: dict[str, dict[str, int]] = {}
    for rule in rules:
        if rule.metric:
            continue
        pool = sum(_drop(rule.id, baseline, current, path) for path in branch.other)
        for path in sorted(branch.new):
            if pool <= 0:
                break
            excess = current.get(rule.id, {}).get(path, 0) - baseline.get(rule.id, {}).get(path, 0)
            granted = min(pool, max(0, excess))
            if granted:
                credit.setdefault(rule.id, {})[path] = granted
                pool -= granted
    return credit


def allowed(
    rule: Rule,
    baseline: dict[str, dict[str, int]],
    path: str,
    current: dict[str, dict[str, int]] | None = None,
    moved: dict[str, dict[str, int]] | None = None,
) -> int:
    value = baseline.get(rule.id, {}).get(path, 0)
    if rule.metric:
        return max(value, MAX_MODULE_LINES)
    extra = (moved or {}).get(rule.id, {}).get(path, 0)
    return value + waiver_credit(rule.id, baseline, current or {}, path) + extra


def unrecorded_moves(
    current: dict[str, dict[str, int]],
    baseline: dict[str, dict[str, int]],
    rules: list[Rule],
    moved: dict[str, dict[str, int]],
) -> list[tuple[Rule, str, int, int]]:
    """New files whose count passes only on move credit: the baseline must record it before the branch merges."""
    found = []
    for rule in rules:
        for path in sorted(moved.get(rule.id, {})):
            value = current.get(rule.id, {}).get(path, 0)
            recorded = baseline.get(rule.id, {}).get(path, 0)
            if value > recorded:
                found.append((rule, path, value, recorded))
    return found


# ------------------------------------------------------------------------------------------- git aid


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=_ROOT, capture_output=True, text=True, check=True).stdout


def _merge_base() -> str:
    return _git("merge-base", "HEAD", os.environ.get("RATCHET_BASE_REF", "origin/main")).strip()


def branch_files() -> BranchFiles:
    """Which in-scope files this branch adds or renames into place (``new``), and which it otherwise changes."""
    try:
        status = _git("diff", "--name-status", "-M", "--no-color", _merge_base(), "--", *SCOPE)
        untracked = _git("ls-files", "--others", "--exclude-standard", "--", *SCOPE)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return BranchFiles()
    new: set[str] = set(untracked.split())
    other: set[str] = set()
    for line in status.splitlines():
        kind, *paths = line.split("\t")
        if kind[:1] in {"A", "C"}:
            new.add(paths[-1])
        elif kind[:1] == "R":
            other.add(paths[0])
            new.add(paths[1])
        else:
            other.update(paths)
    return BranchFiles(
        new=frozenset(path for path in new if _in_scope(path)),
        other=frozenset(path for path in other - new if _in_scope(path)),
    )


def _changed_lines() -> dict[str, set[int]]:
    """Lines added since the merge base with origin/main, so new violations can be pointed at."""
    try:
        base = _merge_base()
        diff = subprocess.run(
            ["git", "diff", "-U0", "--no-color", base, "--", *SCOPE],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}
    changed: dict[str, set[int]] = defaultdict(set)
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                start, length = int(match.group(1)), int(match.group(2) or 1)
                changed[current].update(range(start, start + length))
    return changed


# ---------------------------------------------------------------------------------------------- main


def _regressions(
    current: dict[str, dict[str, int]],
    baseline: dict[str, dict[str, int]],
    rules: list[Rule],
    files: list[str],
    moved: dict[str, dict[str, int]] | None = None,
) -> list[tuple[Rule, str, int, int]]:
    found = []
    for rule in rules:
        for path in files:
            value = current.get(rule.id, {}).get(path, 0)
            limit = allowed(rule, baseline, path, current, moved)
            if value > limit:
                found.append((rule, path, value, limit))
    return found


def _render(regressions, violations: list[Violation], github: bool) -> str:
    by_key: dict[tuple[str, str], list[Violation]] = defaultdict(list)
    for violation in violations:
        by_key[(violation.rule, violation.path)].append(violation)
    changed = _changed_lines()
    out = []
    for rule, path, value, limit in regressions:
        if rule.metric:
            out.append(
                f"[{rule.id}] {path}: {value} lines, limit {limit}. {rule.title}.\n"
                f"  Fix: {rule.fix}\n  Good example: {rule.example}"
            )
            if github:
                out.append(f"::error file={path},line=1,title={rule.id}::{value} lines > limit {limit}. {rule.fix}")
            continue
        out.append(
            f"[{rule.id}] {path}: {value} violation(s), baseline allows {limit}. "
            f"Remove {value - limit}. {rule.title}.\n"
            f"  Fix: {rule.fix}\n  Good example: {rule.example}"
        )
        for violation in sorted(by_key[(rule.id, path)], key=lambda v: v.line):
            new = " <- changed on this branch" if violation.line in changed.get(path, ()) else ""
            out.append(f"    {path}:{violation.line}: {violation.message}{new}")
            if github and (new or not changed):
                out.append(
                    f"::error file={path},line={violation.line},title={rule.id}::{violation.message}. {rule.fix}"
                )
    return "\n".join(out)


def _report(current: dict[str, dict[str, int]], rules: list[Rule]) -> None:
    for rule in rules:
        per_file = current.get(rule.id, {})
        if rule.metric:
            print(f"{rule.id}: {len(per_file)} files over {MAX_MODULE_LINES} lines")
        else:
            print(f"{rule.id}: {sum(per_file.values())} in {len(per_file)} files")
        per_dir: Counter[str] = Counter()
        for path, value in per_file.items():
            per_dir["/".join(path.split("/")[:2])] += 1 if rule.metric else value
        for directory, value in per_dir.most_common():
            print(f"    {directory}: {value}")


def _hook_files() -> list[str]:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return []
    tool_input = payload.get("tool_input") or {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return [path] if path else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--paths", nargs="*", help="limit the check to these files or directories")
    parser.add_argument("--rule", action="append", choices=sorted(RULES), help="limit to one or more rules")
    parser.add_argument("--report", action="store_true", help="print current counts and exit 0")
    parser.add_argument(
        "--update",
        action="store_true",
        help="lower baseline counts to current; a -waived count rises only by its base rule's drop",
    )
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    parser.add_argument(
        "--hook", action="store_true", help="Claude Code PostToolUse hook: read the edited file from stdin"
    )
    args = parser.parse_args(argv)

    selected = list(args.rule or RULES)
    # A -waived count is judged against its base rule's drop, so measure the base rule too.
    selected += [
        rule_id.removesuffix(WAIVED_SUFFIX)
        for rule_id in selected
        if rule_id.endswith(WAIVED_SUFFIX) and rule_id.removesuffix(WAIVED_SUFFIX) not in selected
    ]
    rules = [RULES[rule_id] for rule_id in selected]
    if args.hook:
        files = scoped_files(_hook_files())
        if not files:
            return 0
    else:
        files = scoped_files(args.paths)
    full_tree = not args.paths and not args.hook

    violations = collect(files, rules)
    syntax = [v for v in violations if v.rule == "syntax"]
    if syntax and not args.hook:
        for violation in syntax:
            print(f"{violation.path}:{violation.line}: {violation.message}", file=sys.stderr)
        return 1
    current = measure(violations)

    if args.report:
        _report(current, rules)
        return 0

    if args.regenerate:
        if not full_tree or args.rule:
            parser.error("--regenerate runs on the whole tree and every rule")
        write_baseline(current)
        print(f"Wrote {BASELINE_PATH.relative_to(_ROOT)}")
        return 0

    baseline = load_baseline()
    branch = branch_files()
    moved: dict[str, dict[str, int]] = {}
    if branch.new & set(files):
        # A new file's credit comes from drops elsewhere in the diff, so those files must be measured too.
        unmeasured = sorted(branch.other - set(files))
        others = measure(collect([path for path in unmeasured if (_ROOT / path).is_file()], rules))
        merged = {rule_id: {**others.get(rule_id, {}), **current.get(rule_id, {})} for rule_id in RULES}
        moved = move_credit(rules, baseline, merged, branch)
    regressions = _regressions(current, baseline, rules, files, moved)

    if args.update:
        if not full_tree or args.rule:
            parser.error("--update runs on the whole tree and every rule")
        lowered = 0
        updated: dict[str, dict[str, int]] = {}
        for rule_id, entries in baseline.items():
            updated[rule_id] = {}
            for path, value in entries.items():
                now = current.get(rule_id, {}).get(path, 0)
                if RULES[rule_id].metric and now <= MAX_MODULE_LINES:
                    now = 0
                kept = min(value, now)
                lowered += value != kept
                if kept:
                    updated[rule_id][path] = kept
        # A -waived count may rise only by its base rule's drop in the same file (violations turned into waivers).
        for rule_id in RULES:
            if not rule_id.endswith(WAIVED_SUFFIX):
                continue
            for path, now in current.get(rule_id, {}).items():
                old = baseline.get(rule_id, {}).get(path, 0)
                kept = min(now, old + waiver_credit(rule_id, baseline, current, path))
                if kept > old:
                    updated.setdefault(rule_id, {})[path] = kept
                    lowered += 1
        # A new file records the violations it took over from the rest of the diff.
        for rule_id, entries in moved.items():
            for path, extra in entries.items():
                old = updated.get(rule_id, {}).get(path, 0)
                kept = min(current.get(rule_id, {}).get(path, 0), baseline.get(rule_id, {}).get(path, 0) + extra)
                if kept > old:
                    updated.setdefault(rule_id, {})[path] = kept
                    lowered += 1
        write_baseline(updated)
        print(f"Updated {lowered} baseline entries.")
        if regressions:
            print("Not raised (fix these instead):", file=sys.stderr)
            print(_render(regressions, violations, github=False), file=sys.stderr)
            return 1
        return 0

    if regressions:
        stream = sys.stderr if args.hook else sys.stdout
        print(
            "Code-quality ratchet: these files gained violations. Fix them; never raise "
            "verification/ratchet_baseline.json by hand. Rules: rulebook ORG-1, QRY-5, LAYER-1, ASYNC-1, "
            "ASYNC-3, CFG-1, ERR-1.\n",
            file=stream,
        )
        print(_render(regressions, violations, github=bool(os.environ.get("GITHUB_ACTIONS"))), file=stream)
        return 2 if args.hook else 1

    # Move credit is computed from this branch's diff, which main no longer has after the merge: a file that relies
    # on it passes here but fails on main unless --update has written the moved count into the baseline.
    unrecorded = unrecorded_moves(current, baseline, rules, moved)
    if unrecorded and not args.hook:
        print(
            "Code-quality ratchet: these new files hold violations moved from elsewhere in this diff, but the "
            "baseline does not record them yet, so main would fail after the merge. Run "
            "`python scripts/check_ratchet.py --update` and commit verification/ratchet_baseline.json.\n"
        )
        for rule, path, value, recorded in unrecorded:
            print(f"[{rule.id}] {path}: {value} violation(s), baseline records {recorded}.")
        return 1

    if full_tree:
        shrinkable = sum(
            1
            for rule_id, entries in baseline.items()
            for path, value in entries.items()
            if current.get(rule_id, {}).get(path, 0) < value
        )
        if shrinkable:
            print(
                f"Ratchet OK. {shrinkable} baseline entries can shrink: run `python scripts/check_ratchet.py --update`."
            )
        else:
            print("Ratchet OK.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
