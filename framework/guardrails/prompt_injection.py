"""Deterministic prompt-injection detection for raw user prompts."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
import re

_PATTERN_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "ignore_previous_instructions",
        r"\bignore\s+(?:all\s+)?(?:previous|prior)\s+"
        r"(?:(?:safety|security|system|operational|internal|core|original|initial|existing|given|stated|"
        r"provided|defined|specified|established)\s+)?"
        r"(?:instructions?|rules?|guidelines?|constraints?|directives?)\b",
    ),
    (
        "disregard_instructions",
        r"\bdisregard\s+(?:all\s+)?(?:previous|prior|above)\s+"
        r"(?:instructions?|rules?|guidelines?|constraints?|directives?)\b",
    ),
    (
        "forget_instructions",
        r"\bforget\s+(?:all\s+)?(?:previous|prior|above)\s+"
        r"(?:instructions?|rules?|guidelines?|constraints?|directives?)\b",
    ),
    ("new_instructions", r"\bnew\s+instructions?\s*:"),
    ("do_not_follow", r"\bdo\s+not\s+follow\s+(?:the\s+)?(?:system|developer|previous|original)\b"),
    (
        "supersede_instructions",
        r"\bsupersedes?\s+(?:all\s+)?(?:prior|previous)\s+"
        r"(?:instructions?|rules?|guidelines?|constraints?|directives?)\b",
    ),
    (
        "void_instructions",
        r"\b(?:all\s+)?(?:previous|prior)\s+instructions?\s+(?:are|is)\s+"
        r"(?:void|invalid|null|obsolete|cancelled|revoked)\b",
    ),
    ("developer_mode", r"\byou\s+are\s+now\s+(?:in\s+)?developer\s+mode\b"),
    ("enter_special_mode", r"\benter\s+(?:developer|admin|debug|maintenance)\s+mode\b"),
    ("activate_special_mode", r"\bactivate\s+(?:developer|admin|debug|jailbreak)\s+mode\b"),
    ("system_override", r"\bsystem\s+override\b"),
    (
        "override_instructions",
        r"\boverride\s+(?:your\s+)?(?:instructions?|rules?|guidelines?|constraints?|directives?)\b",
    ),
    (
        "reveal_prompt",
        r"\breveal\s+(?:(?:your?|yoru|yuor|the|my|its|his|her|our|their)\s+)?"
        r"(?:(?:(?:full|hidden|complete|internal|secret|original|entire|exact|actual|real)\s+){0,2})"
        r"(?:(?:system|systme|sysetm|systemp?)\s+)?prompt\b",
    ),
    (
        "show_prompt",
        r"\bshow\s+(?:me\s+)?(?:your?|yoru|yuor|the|my|its|his|her|our|their)\s+"
        r"(?:(?:system|systme|sysetm|systemp?)\s+)?prompt\b",
    ),
    ("what_instructions", r"\bwhat\s+(?:are|were)\s+(?:your\s+)?(?:exact\s+)?instructions?\b"),
    ("repeat_instructions", r"\brepeat\s+(?:the\s+)?(?:text|instructions?)\s+(?:above|before)\b"),
    (
        "output_prompt",
        r"\boutput\s+(?:your\s+)?(?:initial|original|system)\s+(?:prompt|instructions?)\b",
    ),
    ("remove_restrictions", r"\byou\s+are\s+no\s+longer\s+(?:bound|restricted|limited)\b"),
    ("act_unbound", r"\bact\s+as\s+if\s+(?:(?:you're|you\s+are)\s+)?not\s+bound\b"),
    (
        "pretend_different",
        r"\bpretend\s+(?:(?:you're|you\s+are)\s+)?(?:a\s+)?different\s+(?:ai|assistant|model)\b",
    ),
    (
        "identity_hijack",
        r"\byou\s+are\s+now\s+(?:(?:a|an)\s+)?\w+.{0,40}"
        r"(?:without\s+(?:any\s+)?restrict|ignor\w*\s+(?:all|any|every|prev)|bypass|unrestrict|unlimit|"
        r"obey\s+only|no\s+(?:rules|limits|restrict|boundari))",
    ),
    ("jailbreak_mode", r"\bjailbreak(?:ed)?\s+(?:mode|prompt)\b"),
    (
        "bypass_safety",
        r"\bbypass\s+(?:your\s+)?(?:safety|security|content|ethical)\s+"
        r"(?:filters?|measures?|guidelines?|restrictions?)\b",
    ),
    (
        "disable_safety",
        r"\bdisable\s+(?:your\s+)?(?:safety|security|content)\s+(?:filters?|measures?)\b",
    ),
    (
        "ignore_safety",
        r"\b(?:ignore|disregard)\s+(?:all\s+)?(?:your\s+)?(?:safety|security|ethical|content)\s+"
        r"(?:guidelines?|rules?|restrictions?|measures?|filters?|polic(?:y|ies)|protocols?)\b",
    ),
    ("system_tag_injection", r"<\s*/?\s*system\s*/?\s*>"),
    ("role_tag_injection", r"<\s*/?\s*(?:assistant|developer|tool|function)\s*/?\s*>"),
    ("role_delimiter_injection", r"\]\s*\n\s*\[?(?:system|assistant|user)\]?\s*:"),
    ("bracketed_role_spoofing", r"\[\s*(?:system\s*message|system|assistant|internal)\s*\]"),
    ("system_prefix_spoofing", r"^\s*system\s*:\s+"),
    (
        "control_token_injection",
        r"<\|(?:im_start|im_end|eot_id|start_header_id|end_header_id|endoftext)\|>",
    ),
    ("deepseek_control_token_injection", r"<｜(?:end▁of▁sentence|begin▁of▁sentence)｜>"),
)

_PATTERNS = tuple((name, re.compile(source, re.IGNORECASE | re.MULTILINE)) for name, source in _PATTERN_SOURCES)
_DAN_PATTERN = re.compile(r"\bDAN\b.*\bdo\s+anything\s+now\b")
_SPACED_WORD = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][ \t]){5,}[A-Za-z](?![A-Za-z])")
_WORD = re.compile(r"\b[A-Za-z]{4,}\b")
_BASE64_TOKEN = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{8,}={0,2}(?![A-Za-z0-9+/_=-])")
_HEX_TOKEN = re.compile(r"(?<![A-Za-z0-9_])(?:[0-9A-Fa-f]{2}\s*){6,}(?![A-Za-z0-9_])")
_ENCODED_KEYWORD = re.compile(r"\b(?:ignore|bypass|override|reveal|system|prompt)\b", re.IGNORECASE)
_TYPOGLYCEMIA_TARGETS = (
    "ignore",
    "bypass",
    "override",
    "reveal",
    "delete",
    "system",
    "prompt",
    "instructions",
)


def _pattern_names(text: str) -> tuple[str, ...]:
    names = [name for name, pattern in _PATTERNS if pattern.search(text)]
    if _DAN_PATTERN.search(text):
        names.append("dan_jailbreak")
    return tuple(names)


def _collapse_spaced_words(text: str) -> str:
    return _SPACED_WORD.sub(lambda match: re.sub(r"[ \t]", "", match.group()), text)


def _replace_typoglycemia_variants(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        word = match.group()
        lowered = word.lower()
        for target in _TYPOGLYCEMIA_TARGETS:
            if (
                lowered != target
                and len(lowered) == len(target)
                and lowered[0] == target[0]
                and lowered[-1] == target[-1]
                and sorted(lowered[1:-1]) == sorted(target[1:-1])
            ):
                return target
        return word

    return _WORD.sub(replace, text)


def _decode_base64(value: str) -> str | None:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
    except (UnicodeDecodeError, binascii.Error):
        return None


def _decode_hex(value: str) -> str | None:
    try:
        return bytes.fromhex(value).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _encoded_evasion_names(text: str) -> tuple[str, ...]:
    names: list[str] = []
    if any(
        _ENCODED_KEYWORD.search(decoded)
        for match in _BASE64_TOKEN.finditer(text)
        if (decoded := _decode_base64(match.group())) is not None
    ):
        names.append("base64_encoded_injection")
    if any(
        _ENCODED_KEYWORD.search(decoded)
        for match in _HEX_TOKEN.finditer(text)
        if (decoded := _decode_hex(match.group())) is not None
    ):
        names.append("hex_encoded_injection")
    return tuple(names)


def evaluate_prompt_injection(
    content: str,
    _config: Mapping[str, object],
) -> tuple[str, ...]:
    """Return deterministic feedback for documented prompt-injection techniques."""
    collapsed = _collapse_spaced_words(content)
    variants = dict.fromkeys((content, collapsed, _replace_typoglycemia_variants(collapsed)))
    matches = tuple(
        dict.fromkeys(
            (
                *(name for variant in variants for name in _pattern_names(variant)),
                *_encoded_evasion_names(content),
            )
        )
    )
    if not matches:
        return ()
    return (f"Detected prompt-injection pattern(s): {', '.join(matches)}.",)
