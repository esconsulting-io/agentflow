# path: agentflow_core/execution/example.py
def is_runtime(principal) -> bool:
    return getattr(principal, "token_use", None) == "runtime_session"  # expect: SEC-5/principal-getattr


def tenant_of(current_user) -> str | None:
    return getattr(current_user, "tenant_name", None)  # expect: SEC-5/principal-getattr


def scope_of(ctx) -> object:
    return getattr(ctx.auth, "runtime_scope_path", ())  # expect: SEC-5/principal-getattr
