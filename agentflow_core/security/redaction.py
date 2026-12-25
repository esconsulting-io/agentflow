"""Best-effort redaction and bounding for externally visible diagnostics."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import dataclasses
import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, quote_plus

# Structured keys use exact/suffix matching so ``openai_api_key`` and
# ``githubAccessToken`` are redacted while LLM metric fields such as
# ``input_tokens`` and ``token_count`` remain useful diagnostics.
_SENSITIVE_KEY_NAMES = frozenset(
    {
        "apikey",
        "api_key",
        "authorization",
        "bearer",
        "cookie",
        "credential",
        "credentials",
        "password",
        "passwd",
        "private_key",
        "secret",
        "secret_value",
        "cookie_header",
        "authorization_header",
        "token",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "apikey",
    "api_key",
    "credential",
    "credentials",
    "password",
    "passwd",
    "private_key",
    "secret",
    "token",
)

_SENSITIVE_KEY_NORMALIZED_SUFFIXES = tuple(f"_{suffix}" for suffix in _SENSITIVE_KEY_SUFFIXES)
_KEY_NORMALIZER_RE = re.compile(r"[^a-z0-9]+")

SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]+"),
    re.compile(r"\bxai-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{12,}"),
    re.compile(r"\bya29\.[A-Za-z0-9._-]+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
)

# Secrets embedded in free-text diagnostics (exception messages, error
# strings, URLs) as ``key=value`` / ``key: value`` pairs or credential-shaped
# ``Bearer`` tokens. Structured key checks only see dict keys, and
# ``SENSITIVE_VALUE_PATTERNS`` only matches well-formed token shapes, so a
# flattened ``?api_key=plaintext`` or
# ``authorization: Token x`` would otherwise leak. The key alternation is
# anchored and scoped to the same secret vocabulary so observability
# fields like ``total_tokens=1801`` are not redacted. Authorization header
# values are stripped first (whitespace-permissive so a scheme-prefixed value is
# fully covered), then loose Bearer tokens, then generic secret pairs. The
# capture groups preserve the key and separator (``api_key=[REDACTED]``).
#
# The value capture matches a whole quoted string first (``"..."`` /
# ``'...'``) so a space-containing secret is fully redacted instead of
# leaking everything after the first space; only when unquoted does it
# fall back to a single ``[^,\s;&]+`` token, which keeps following prose
# (``token=abc leaked``) and adjacent query params intact.
_INLINE_VALUE = r"""("[^"]*"|'[^']*'|[^,\s;&]+)"""
_INLINE_AUTHORIZATION_RE = re.compile(r"\b((?:proxy-)?authorization)(\s*[:=]\s*)([^,;&]+)", re.IGNORECASE)
_COOKIE_HEADER_RE = re.compile(r"\b((?:set-)?cookie)([ \t]*:[ \t]*)[^\r\n]+", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@?#]+@", re.IGNORECASE)
_INLINE_BEARER_TOKEN_RE = re.compile(
    r"\bBearer\s+(?=[A-Za-z0-9._~+/=-]{16,}\b)[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
_INLINE_SECRET_PAIR_RE = re.compile(
    r"\b(api[_-]?key|apikey|appid|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"id[_-]?token|bearer[_-]?token|token|secret|password|passwd|key)"
    r"(\s*[:=]\s*)"
    rf"{_INLINE_VALUE}",
    re.IGNORECASE,
)


# Necessary substrings only: false positives still pass through every original
# matcher. Never retain input text in a cache. C-level substring scans avoid
# running all secret matchers over every plain prompt/schema string.
_PATTERN_PREFIXES = (
    ("sk-",),
    ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"),
    ("AKIA",),
    ("AIza",),
    ("xox",),
    ("xai-",),
    ("eyJ",),
    ("sk_live_", "sk_test_"),
    ("ya29.",),
    ("-----BEGIN ",),
)
_TOKEN_PREFIXES = tuple(prefix for prefixes in _PATTERN_PREFIXES for prefix in prefixes)
_INLINE_KEY_MARKERS = ("authorization", "key", "appid", "token", "secret", "password", "passwd")
_IGNORECASE_FOLD = str.maketrans({"ı": "i", "ſ": "s", "\u0307": None})


def _may_contain_secret(value: str) -> bool:
    if any(prefix in value for prefix in _TOKEN_PREFIXES):
        return True
    lowered = value.lower()
    if not lowered.isascii():
        # Python's IGNORECASE also matches dotted/dotless I, long S and Kelvin
        # K against ASCII letters. lower() handles K; preserve the other cases
        # in this necessary-substring guard too. Extra matches remain harmless.
        lowered = lowered.translate(_IGNORECASE_FOLD)
    if ("://" in value and "@" in value) or (":" in value and "cookie" in lowered):
        return True
    if "bearer" in lowered:
        return True
    return (":" in value or "=" in value) and any(marker in lowered for marker in _INLINE_KEY_MARKERS)


def is_sensitive_key(key: Any) -> bool:
    """Return whether a structured field name conventionally carries a secret."""
    normalized = _KEY_NORMALIZER_RE.sub("_", str(key).lower()).strip("_")
    compact = normalized.replace("_", "")
    if normalized in _SENSITIVE_KEY_NAMES or compact in _SENSITIVE_KEY_NAMES:
        return True
    return normalized.endswith(_SENSITIVE_KEY_NORMALIZED_SUFFIXES) or compact.endswith(_SENSITIVE_KEY_SUFFIXES)


def redact_known_secrets(value: Any, secrets: Collection[str]) -> Any:
    """Remove resolved credentials from JSON payloads without truncating response data.

    Providers may echo a secret under any key, in a URL, or inside serialized
    JSON. Match known values rather than guessing from response field names.
    This covers ordinary echoes, not arbitrary transformations by hostile code.
    """
    variants = {
        variant
        for secret in secrets
        if secret
        for variant in (
            secret,
            quote(secret, safe=""),
            quote_plus(secret, safe="*"),
            json.dumps(secret, ensure_ascii=True)[1:-1],
            json.dumps(secret, ensure_ascii=False)[1:-1],
        )
    }
    if not variants:
        return value
    # JSON strings can themselves be embedded in a diagnostic JSON string.
    # Each serialization adds backslashes; cover those layers without decoding
    # or reshaping the provider's payload.
    pattern = re.compile(
        "|".join(re.escape(secret).replace(r"\\", r"\\+") for secret in sorted(variants, key=len, reverse=True))
    )

    def redact(item: Any) -> Any:
        if isinstance(item, str):
            return pattern.sub(lambda _match: "[REDACTED]", item)
        if isinstance(item, dict):
            return {redact(key): redact(child) for key, child in item.items()}
        if isinstance(item, list):
            return [redact(child) for child in item]
        return item

    return redact(value)


def truncate_text(text: str, *, max_chars: int) -> tuple[str, int]:
    """Bound ``text`` to ``max_chars`` and report how many characters were omitted.

    The ``...<truncated N chars>`` marker counts toward ``max_chars``. A bound too
    small to hold the marker plus any kept text cuts to ``max_chars`` without one.
    """
    if len(text) <= max_chars:
        return text, 0
    kept = max_chars - len(f"...<truncated {len(text)} chars>")
    if kept <= 0:
        kept = max(max_chars, 0)
        return text[:kept], len(text) - kept
    return f"{text[:kept]}...<truncated {len(text) - kept} chars>", len(text) - kept


def redact_text(value: str, *, max_chars: int = 4096) -> str:
    """Redact obvious secret values and bound string size."""
    if not _may_contain_secret(value):
        bounded, _omitted = truncate_text(value, max_chars=max_chars)
        return bounded
    text = value
    lowered = value.lower()
    if not lowered.isascii():
        lowered = lowered.translate(_IGNORECASE_FOLD)
    # Each guard is necessary for that matcher, not for the whole redactor.
    # A prompt mentioning "key" must not trigger unrelated token scans.
    # Substitutions only introduce [REDACTED] (and the already-present Bearer
    # label), so they cannot introduce a previously absent secret prefix.
    if "cookie" in lowered and ":" in value:
        text = _COOKIE_HEADER_RE.sub(r"\1\2[REDACTED]", text)
    if "://" in value and "@" in value:
        text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    if "authorization" in lowered:
        text = _INLINE_AUTHORIZATION_RE.sub(r"\1\2[REDACTED]", text)
    if "bearer" in lowered:
        text = _INLINE_BEARER_TOKEN_RE.sub("Bearer [REDACTED]", text)
    if (":" in value or "=" in value) and any(marker in lowered for marker in _INLINE_KEY_MARKERS):
        text = _INLINE_SECRET_PAIR_RE.sub(r"\1\2[REDACTED]", text)
    for pattern, prefixes in zip(SENSITIVE_VALUE_PATTERNS, _PATTERN_PREFIXES, strict=True):
        if any(prefix in value for prefix in prefixes):
            text = pattern.sub("[REDACTED]", text)
    bounded, _omitted = truncate_text(text, max_chars=max_chars)
    return bounded


def error_payload_from_exception(exc: BaseException) -> dict[str, str]:
    """Build a redacted, bounded error payload for persisted diagnostics."""
    return {
        "error_type": redact_text(type(exc).__name__, max_chars=256),
        "error_message": redact_text(str(exc)),
    }


def exception_log_data(exc: BaseException, *, max_chars: int = 500) -> dict[str, str]:
    """The ``data=`` fields for a log line about a caught exception: its type and a redacted, bounded copy of its text.

    Log messages stay fixed text (ERR-4/exception-text-log); the exception's own text goes here instead.
    """
    return {"error_type": type(exc).__name__, "error": redact_text(str(exc), max_chars=max_chars)}


def exception_type_names(exc: BaseException) -> str:
    """The type of ``exc`` and of what it was raised from, such as ``PyJWKClientConnectionError from ConnectTimeout``.

    For failures whose text can quote a credential. Log it with ``exc_info=False``: a traceback prints that text too.
    """
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        names.append(type(current).__name__)
        seen.add(id(current))
        current = current.__cause__
    return " from ".join(names)


def redact_value(
    value: Any,
    *,
    max_depth: int = 4,
    max_items: int = 25,
    max_string: int = 4096,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """Redact secret-bearing keys and bound nested JSON-like values."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, max_chars=max_string)
    if isinstance(value, (bytes, bytearray)):
        return redact_text(bytes(value).decode("utf-8", errors="replace"), max_chars=max_string)
    if _depth >= max_depth:
        return "<max_depth_exceeded>"
    if _seen is None:
        _seen = set()

    object_id = id(value)
    if object_id in _seen:
        return "<recursive>"
    _seen.add(object_id)
    try:
        if isinstance(value, Mapping):
            result: dict[Any, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= max_items:
                    result["<truncated>"] = f"{len(value) - max_items} additional items omitted"
                    break
                if is_sensitive_key(key):
                    result[key] = "[REDACTED]"
                else:
                    result[key] = redact_value(
                        item,
                        max_depth=max_depth,
                        max_items=max_items,
                        max_string=max_string,
                        _depth=_depth + 1,
                        _seen=_seen,
                    )
            return result
        if isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
            redacted = [
                redact_value(
                    item,
                    max_depth=max_depth,
                    max_items=max_items,
                    max_string=max_string,
                    _depth=_depth + 1,
                    _seen=_seen,
                )
                for item in items[:max_items]
            ]
            if len(items) > max_items:
                redacted.append(f"<truncated {len(items) - max_items} items>")
            return redacted
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            # Read fields shallowly: ``dataclasses.asdict`` deep-copies every leaf, which raises for fields that hold
            # live objects (an event loop, a database driver's statement cache) and would replace the error being
            # redacted with that TypeError.
            return redact_value(
                {f.name: getattr(value, f.name) for f in dataclasses.fields(value)},
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            try:
                dumped = model_dump(mode="json")
            except TypeError:
                dumped = model_dump()
            return redact_value(
                dumped,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        if isinstance(value, SimpleNamespace):
            return redact_value(
                vars(value),
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
                _depth=_depth + 1,
                _seen=_seen,
            )
        return redact_text(str(value), max_chars=max_string)
    finally:
        _seen.discard(object_id)
