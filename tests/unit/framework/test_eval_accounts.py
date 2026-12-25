from __future__ import annotations

from agentflow_core.evals.eval_accounts import resolve_named_account_key

_ACCOUNTS = {
    "acc-acme-001": {"name": "Acme Corp", "search_queries": ["acme"]},
    "acc-adams-001": {"name": "Adams Group", "search_queries": ["adams"]},
    "acc-northwind-001": {"name": "Northwind Trading", "search_queries": ["northwind"]},
}


def test_resolve_named_account_key_matches_exact_name() -> None:
    assert resolve_named_account_key("Adams Group", accounts=_ACCOUNTS) == "acc-adams-001"


def test_resolve_named_account_key_matches_unique_search_token() -> None:
    assert resolve_named_account_key("Adams Group renewal", accounts=_ACCOUNTS) == "acc-adams-001"


def test_resolve_named_account_key_does_not_match_embedded_alias() -> None:
    assert resolve_named_account_key("acmeadams", accounts=_ACCOUNTS) is None


def test_resolve_named_account_key_ignores_short_aliases() -> None:
    accounts = {
        **_ACCOUNTS,
        "acc-short-001": {"name": "Short Co", "search_queries": ["am"]},
    }
    assert resolve_named_account_key("am", accounts=accounts) is None


def test_resolve_named_account_key_returns_none_when_two_aliases_match() -> None:
    assert resolve_named_account_key("Acme and Adams", accounts=_ACCOUNTS) is None
