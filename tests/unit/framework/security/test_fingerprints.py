from __future__ import annotations

import hashlib

import pytest

from framework.security.fingerprints import credential_fingerprint

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_credential_fingerprint_is_stable_and_not_a_raw_digest() -> None:
    credential = "sk-secret-value"

    fingerprint = credential_fingerprint(credential)

    assert fingerprint == credential_fingerprint(credential)
    assert len(fingerprint) == 64
    assert fingerprint != hashlib.sha256(credential.encode()).hexdigest()


def test_credential_fingerprint_distinguishes_credentials() -> None:
    assert credential_fingerprint("first") != credential_fingerprint("second")
