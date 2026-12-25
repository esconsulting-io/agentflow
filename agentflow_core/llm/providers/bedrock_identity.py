"""Bounded process reuse of the platform AWS credential provider and payer identity."""

from collections import OrderedDict
import hashlib
import json
from threading import Lock, Thread
import time
from typing import Any

import boto3
from botocore.config import Config

from agentflow_core.config import environment as envvars
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

_TTL_SECONDS = 30.0
# An identity confirmed for the same frozen credential material is served for
# up to five minutes while one background STS call re-confirms it, matching the
# provider model-list stale bound. Older identities block on STS.
_IDENTITY_STALE_MAX_AGE_SECONDS = 300.0
_MAX_ENTRIES = 32
_lock = Lock()
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: under _lock; evicts past _MAX_ENTRIES
_sessions: OrderedDict[str, tuple[float, Any]] = OrderedDict()
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: under _lock; pruned to _MAX_ENTRIES
_identities: OrderedDict[str, tuple[float, dict[str, str]]] = OrderedDict()
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: under _lock; one thread per cached identity
_identity_refreshes: dict[str, Thread] = {}
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: under _lock; evicts past _MAX_ENTRIES
_credential_presence: OrderedDict[str, tuple[float, bool]] = OrderedDict()


def create_aws_client(service_name: str, **kwargs: Any) -> Any:
    """Create a caller-owned AWS client with bounded connections and I/O.

    Keep caller credentials, endpoint, signing and retry policies intact. The service or
    context that owns the returned client must close it when its work finishes.
    """
    config = Config(connect_timeout=10, read_timeout=60, max_pool_connections=100)
    explicit_config = kwargs.pop("config", None)
    if explicit_config is not None:
        config = config.merge(explicit_config)
    return boto3.client(service_name, config=config, **kwargs)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _session_key(region: str) -> str:
    return _digest(
        [region, {k: v for k, v in envvars.process_environment().items() if k.startswith("AWS_") or k == "BOTO_CONFIG"}]
    )


def _session(session_key: str, region: str) -> Any:
    """Return the reusable SDK session for ``session_key``; the caller holds ``_lock``."""
    now = time.monotonic()
    entry = _sessions.get(session_key)
    if entry is None or now >= entry[0]:
        session = boto3.Session(region_name=region)
        if len(_sessions) >= _MAX_ENTRIES:
            _sessions.popitem(last=False)
        _sessions[session_key] = (now + _TTL_SECONDS, session)
        return session
    _sessions.move_to_end(session_key)
    return entry[1]


def clear_platform_identity_cache_for_testing() -> None:
    """Forget every reused SDK session, confirmed identity and credential-presence verdict.

    The next lookup starts from the AWS default credential chain again. Background
    identity refreshes already running are left to finish.
    """
    with _lock:
        _sessions.clear()
        _identities.clear()
        _credential_presence.clear()


def platform_aws_credentials_available(region: str) -> bool:
    """Whether the AWS default credential chain yields credentials in this environment.

    The verdict is reused for 30s per environment, so a host without AWS
    credentials walks the chain (including its metadata-endpoint lookups) at
    most once per window.
    """
    session_key = _session_key(region)
    with _lock:
        now = time.monotonic()
        cached = _credential_presence.get(session_key)
        if cached is not None and now < cached[0]:
            _credential_presence.move_to_end(session_key)
            return cached[1]
        available = _session(session_key, region).get_credentials() is not None
        if len(_credential_presence) >= _MAX_ENTRIES:
            _credential_presence.popitem(last=False)
        _credential_presence[session_key] = (now + _TTL_SECONDS, available)
        return available


def _caller_identity_components(session: Any, region: str, frozen: Any) -> dict[str, str]:
    client = session.client(
        "sts",
        region_name=region,
        aws_access_key_id=frozen.access_key,
        aws_secret_access_key=frozen.secret_key,
        aws_session_token=frozen.token,
        config=Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"}),
    )
    try:
        caller = client.get_caller_identity()
    finally:
        client.close()
    account_id, principal_arn, principal_user_id = (caller.get(key) for key in ("Account", "Arn", "UserId"))
    if not all(isinstance(value, str) and value for value in (account_id, principal_arn, principal_user_id)):
        raise RuntimeError("AWS STS returned an incomplete caller identity")
    components = {
        "auth_mode": "aws_default_chain",
        "aws_region": region,
        "aws_account_id": account_id,
        "aws_principal_arn": principal_arn,
        "aws_principal_user_id": principal_user_id,
        "aws_access_key_id": frozen.access_key,
        "aws_secret_access_key": frozen.secret_key,
    }
    if frozen.token:
        components["aws_session_token"] = frozen.token
    return components


def _store_identity(identity_key: str, confirmed_at: float, components: dict[str, str]) -> None:
    """Record a confirmed identity; the caller holds ``_lock``."""
    _identities[identity_key] = (confirmed_at, components)
    _identities.move_to_end(identity_key)
    while len(_identities) > _MAX_ENTRIES:
        _identities.popitem(last=False)


def _refresh_identity(identity_key: str, session: Any, region: str, frozen: Any, stale_confirmed_at: float) -> None:
    """Re-confirm a stale identity; a failure ends stale serving so the next caller blocks on STS."""
    try:
        try:
            components = _caller_identity_components(session, region, frozen)
        except Exception as exc:  # noqa: BLE001 - botocore exposes heterogeneous failures
            get_logger().warning(
                "Bedrock platform identity refresh failed; the stale identity is no longer served",
                event="bedrock.platform_identity_refresh_failed",
                data={
                    "aws_region": region,
                    "error_type": type(exc).__name__,
                    "error": redact_text(str(exc)),
                    "stale_age_seconds": time.monotonic() - stale_confirmed_at,
                },
                exc_info=True,
            )
            with _lock:
                cached = _identities.get(identity_key)
                if cached is not None and cached[0] == stale_confirmed_at:
                    del _identities[identity_key]
            return
        with _lock:
            _store_identity(identity_key, time.monotonic(), components)
    finally:
        with _lock:
            _identity_refreshes.pop(identity_key, None)


def resolve_platform_bedrock_identity(region: str) -> dict[str, str]:
    """Refresh SDK credentials on every use; reuse STS only for identical frozen material.

    The synchronous lock coalesces cold callers running in worker threads. No
    application/tenant authorization is cached here. Environment changes select
    a new SDK session immediately; profile-file changes are bounded by 30s.
    Past 30s an identity is served stale, up to its maximum age, while one
    background thread re-confirms it with STS.
    """
    session_key = _session_key(region)
    with _lock:
        session = _session(session_key, region)
        credentials = session.get_credentials()
        if credentials is None:
            raise RuntimeError("AWS default credential chain returned no credentials")
        frozen = credentials.get_frozen_credentials()
        now = time.monotonic()
        identity_key = _digest([region, frozen.access_key, frozen.secret_key, frozen.token])
        cached = _identities.get(identity_key)
        if cached is not None:
            confirmed_at, components = cached
            age = now - confirmed_at
            if age < _IDENTITY_STALE_MAX_AGE_SECONDS:
                if age >= _TTL_SECONDS and identity_key not in _identity_refreshes:
                    refresh = Thread(
                        target=_refresh_identity,
                        args=(identity_key, session, region, frozen, confirmed_at),
                        name="bedrock-identity-refresh",
                        daemon=True,
                    )
                    _identity_refreshes[identity_key] = refresh
                    refresh.start()
                _identities.move_to_end(identity_key)
                return dict(components)
            del _identities[identity_key]
        components = _caller_identity_components(session, region, frozen)
        _store_identity(identity_key, now, components)
        return dict(components)
