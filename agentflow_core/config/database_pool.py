"""Pool defaults and strict integer settings shared by connection and admission configuration."""

from agentflow_core.config import environment as envvars

# Per-tenant SQLAlchemy pool defaults, shared by the engine builder
# (framework/database/connection.py), the ``DatabaseConfig`` field defaults,
# and the admission-limit validation
# (framework/database/tenant_registry.py) so the invariant check and the pool
# it guards can never disagree about the defaults. Base pool slots are held
# while idle; overflow slots are opened for bursts and closed on return, so
# burst capacity lives in overflow. The admission limit must stay at or below
# pool + overflow — validated when the managed tenant registry is constructed
# with the registry enabled.
DB_POOL_SIZE_DEFAULT = 1
DB_MAX_OVERFLOW_DEFAULT = 10


def parse_env_int(name: str, default: int, *, minimum: int) -> int:
    """Read an integer env var, holding it to ``minimum``.

    An unparseable or out-of-bounds value raises rather than falling back to the
    default: a typo in a pool/concurrency knob must not silently ship the
    shipped-default sizing under an operator who believes they retuned it.
    """
    raw = envvars.read_env(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if value < minimum:
        raise ValueError(f"{name} must be greater than or equal to {minimum}")
    return value
