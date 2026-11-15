from __future__ import annotations

from types import SimpleNamespace

from framework.evals.actor import (
    DEFAULT_EVAL_ACTOR_EMAIL,
    DEFAULT_EVAL_ACTOR_NAME,
    DEFAULT_EVAL_ACTOR_SUBJECT,
    EVAL_ENVIRONMENT_HEADER,
    EVAL_GUARDRAILS_HEADER,
    eval_actor_request_headers,
    eval_environment_from_headers,
    eval_guardrails_enabled_from_header,
    eval_guardrails_enabled_from_headers,
    principal_for_eval_environment,
    principal_for_eval_environment_request,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _machine_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("contoso-api-client@clients", kind="service"),
        principal_type="machine",
        email="service-user",
        tenant_name="contoso",
        name="contoso-api",
    )


def _dev_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="dev.user@example.com",
        tenant_name="contoso",
        name="Dev User",
    )


def test_principal_for_eval_environment_leaves_non_eval_principal_unchanged():
    principal = _dev_principal()
    assert principal_for_eval_environment(principal, eval_environment=None) is principal


def test_principal_for_eval_environment_preserves_human_approval_ownership():
    principal = _dev_principal()
    actor = principal_for_eval_environment(principal, eval_environment="generic")

    assert actor is principal
    assert actor.user_id == principal.user_id


def test_principal_for_eval_environment_delegates_machine_tokens_to_eval_actor():
    principal = _machine_principal()
    actor = principal_for_eval_environment(principal, eval_environment="generic")

    assert actor.identity.subject == DEFAULT_EVAL_ACTOR_SUBJECT
    assert actor.name == DEFAULT_EVAL_ACTOR_NAME
    assert actor.email == DEFAULT_EVAL_ACTOR_EMAIL
    assert actor.delegated_actor is not None
    assert actor.delegated_actor.identity == actor.identity
    assert actor.credential_identity == principal.identity
    assert actor.principal_kind == "human"


def test_eval_actor_request_headers_are_empty():
    assert eval_actor_request_headers(auth_mode="none") == {}
    assert eval_actor_request_headers(auth_mode="m2m") == {}
    assert eval_actor_request_headers(auth_mode="user") == {}


def test_eval_environment_from_headers():
    assert eval_environment_from_headers({}) is None
    assert eval_environment_from_headers({EVAL_ENVIRONMENT_HEADER: "generic"}) == "generic"
    assert eval_environment_from_headers({}) is None


def test_eval_guardrails_enabled_from_headers_defaults_off_for_eval_environment():
    assert eval_guardrails_enabled_from_headers({}) is None
    assert eval_guardrails_enabled_from_headers({EVAL_ENVIRONMENT_HEADER: "generic"}) is False
    assert (
        eval_guardrails_enabled_from_headers({EVAL_ENVIRONMENT_HEADER: "generic", EVAL_GUARDRAILS_HEADER: "enabled"})
        is True
    )
    assert eval_guardrails_enabled_from_header("disabled", eval_environment="generic") is False


def test_principal_for_eval_environment_request_applies_environment_header():
    principal = _dev_principal()
    request = SimpleNamespace(headers={EVAL_ENVIRONMENT_HEADER: "generic"})
    actor = principal_for_eval_environment_request(principal, request)

    assert actor is principal
