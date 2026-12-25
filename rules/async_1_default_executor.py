"""ASYNC-1/default-executor: auth and S3 code never queues on the shared default executor."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import Rule, Scope, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        name = call_name(node.func)
        if name == "to_thread" and receiver(node.func) == "asyncio":
            yield node.lineno, "asyncio.to_thread(...) runs on the default executor"
        elif (
            name == "run_in_executor"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value is None
        ):
            yield node.lineno, "run_in_executor(None, ...) runs on the default executor"
        elif name == "run_with_timeout" and not any(kw.arg == "_executor" for kw in node.keywords):
            yield node.lineno, "run_with_timeout(...) without _executor= runs on the default executor"


RULE = Rule(
    id="ASYNC-1/default-executor",
    title="auth or S3 work on the shared default executor",
    detector=Visitor(check),
    scope=Scope(
        include=(
            "agentflow_core/app/middleware/**",
            "agentflow_core/app/auth_*.py",
            "agentflow_core/security/jwks.py",
            "agentflow_core/slack/user_links.py",
            "agentflow_core/teams/**",
            "agentflow_core/storage/bucket_lifecycle.py",
            "agentflow_core/storage/s3_service.py",
        )
    ),
    fix=(
        "Token verification needs no thread: get signing keys from `AsyncJwksCache` (agentflow_core.security.jwks). "
        "Blocking S3 SDK calls run on the S3 pool: `_in_s3_pool(fn)` or `run_with_timeout(fn, ..., "
        "_executor=get_s3_executor())` (agentflow_core.utils.executors)."
    ),
    example="agentflow_core/storage/s3_service.py",
    rationale=(
        "The default executor is one small pool shared by the whole process. A burst of long S3 transfers queued "
        "there used to stall JWKS lookups, so every authenticated request waited behind uploads."
    ),
)
