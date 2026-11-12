"""Bounded process reuse of the platform AWS credential provider and payer identity."""

from collections import OrderedDict
import hashlib
import json
import os
from threading import Lock
import time
from typing import Any

import boto3
from botocore.config import Config

_TTL_SECONDS = 30.0
_MAX_ENTRIES = 32
_lock = Lock()
_sessions: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_identities: OrderedDict[str, tuple[float, dict[str, str]]] = OrderedDict()
_credential_presence: OrderedDict[str, tuple[float, bool]] = OrderedDict()


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _session_key(region: str) -> str:
    return _digest([region, {k: v for k, v in os.environ.items() if k.startswith("AWS_") or k == "BOTO_CONFIG"}])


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


def resolve_platform_bedrock_identity(region: str) -> dict[str, str]:
    """Refresh SDK credentials on every use; reuse STS only for identical frozen material.

    The synchronous lock coalesces cold callers running in worker threads. No
    application/tenant authorization is cached here. Environment changes select
    a new SDK session immediately; profile-file changes are bounded by 30s.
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
        if cached is not None and now < cached[0]:
            _identities.move_to_end(identity_key)
            return dict(cached[1])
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
        if len(_identities) >= _MAX_ENTRIES:
            _identities.popitem(last=False)
        _identities[identity_key] = (now + _TTL_SECONDS, components)
        return dict(components)
