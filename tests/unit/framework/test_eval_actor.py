from __future__ import annotations

from types import SimpleNamespace

from framework.evals.actor import (
    DEFAULT_EVAL_ACTOR_EMAIL,
    DEFAULT_EVAL_ACTOR_NAME,
    DEFAULT_EVAL_ACTOR_SUBJECT,
    EVAL_FIXTURE_SET_HEADER,
    EVAL_GUARDRAILS_HEADER,
    eval_actor_request_headers,
    eval_fixture_set_from_headers,
    eval_guardrails_enabled_from_header,
    eval_guardrails_enabled_from_headers,
    principal_for_eval_fixture,
    principal_for_eval_fixture_request,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _machine_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("syncly-api-client@clients", kind="service"),
        principal_type="machine",
        email="service-user",
        tenant_name="syncly",
        name="syncly-api",
    )


def _dev_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="justin@syncly.com",
        tenant_name="syncly",
        name="Justin Swansburg",
    )


def test_principal_for_eval_fixture_leaves_non_eval_principal_unchanged():
    principal = _dev_principal()
    assert principal_for_eval_fixture(principal, fixture_set=None) is principal


def test_principal_for_eval_fixture_replaces_dev_bypass_identity():
    principal = _dev_principal()
    actor = principal_for_eval_fixture(principal, fixture_set="core")

    assert actor.identity.subject == DEFAULT_EVAL_ACTOR_SUBJECT
    assert actor.name == DEFAULT_EVAL_ACTOR_NAME
    assert actor.email == DEFAULT_EVAL_ACTOR_EMAIL
    assert actor.delegated_actor is None
    assert actor.user_id == actor.identity.user_id
    assert actor.tenant_name == principal.tenant_name


def test_principal_for_eval_fixture_delegates_machine_tokens_to_eval_actor():
    principal = _machine_principal()
    actor = principal_for_eval_fixture(principal, fixture_set="core")

    assert actor.identity.subject == DEFAULT_EVAL_ACTOR_SUBJECT
    assert actor.name == DEFAULT_EVAL_ACTOR_NAME
    assert actor.email == DEFAULT_EVAL_ACTOR_EMAIL
    assert actor.delegated_actor is not None
    assert actor.delegated_actor.identity == actor.identity
    assert actor.credential_identity == principal.identity
    assert actor.principal_type == "user"


def test_eval_actor_request_headers_are_empty():
    assert eval_actor_request_headers(auth_mode="none") == {}
    assert eval_actor_request_headers(auth_mode="m2m") == {}
    assert eval_actor_request_headers(auth_mode="user") == {}


def test_eval_fixture_set_from_headers():
    assert eval_fixture_set_from_headers({}) is None
    assert eval_fixture_set_from_headers({EVAL_FIXTURE_SET_HEADER: "core"}) == "core"
    assert eval_fixture_set_from_headers({EVAL_FIXTURE_SET_HEADER: "  "}) is None


def test_eval_guardrails_enabled_from_headers_defaults_off_for_fixture_eval():
    assert eval_guardrails_enabled_from_headers({}) is None
    assert eval_guardrails_enabled_from_headers({EVAL_FIXTURE_SET_HEADER: "core"}) is False
    assert (
        eval_guardrails_enabled_from_headers({EVAL_FIXTURE_SET_HEADER: "core", EVAL_GUARDRAILS_HEADER: "enabled"})
        is True
    )
    assert eval_guardrails_enabled_from_header("disabled", fixture_set="core") is False


def test_principal_for_eval_fixture_request_applies_fixture_header():
    principal = _dev_principal()
    request = SimpleNamespace(headers={EVAL_FIXTURE_SET_HEADER: "core"})
    actor = principal_for_eval_fixture_request(principal, request)

    assert actor.identity.subject == DEFAULT_EVAL_ACTOR_SUBJECT
    assert actor.user_id == actor.identity.user_id
