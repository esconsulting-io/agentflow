import pytest

from framework.exceptions import ToolError
from tools.salesforce import rep_to_account_mapping as mapping


def test_detect_primary_object_name_from_soql():
    assert (
        mapping.detect_primary_object_name(
            "SELECT Id, Name FROM Account WHERE Name != NULL LIMIT 10"
        )
        == "Account"
    )
    assert (
        mapping.detect_primary_object_name(
            "select id from opportunity where amount > 0 limit 5"
        )
        == "Opportunity"
    )
    assert mapping.detect_primary_object_name("SELECT Id") is None


def test_inject_scope_where_clause_without_existing_where():
    query = "SELECT Id, Name FROM Account LIMIT 10"
    scope = "OwnerId = '005ABC'"
    assert (
        mapping.inject_scope_where_clause(query, scope)
        == "SELECT Id, Name FROM Account WHERE (OwnerId = '005ABC') LIMIT 10"
    )


def test_inject_scope_where_clause_with_existing_where_and_suffix():
    query = "SELECT Id FROM Account WHERE Type = 'Customer' ORDER BY Name LIMIT 50"
    scope = "OwnerId = '005ABC'"
    assert (
        mapping.inject_scope_where_clause(query, scope)
        == "SELECT Id FROM Account WHERE (OwnerId = '005ABC') AND (Type = 'Customer') ORDER BY Name LIMIT 50"
    )


def test_inject_scope_where_clause_ignores_suffix_keywords_inside_string_literals():
    query = "SELECT Id FROM Account WHERE Name = 'Limit Corp' LIMIT 10"
    scope = "OwnerId = '005ABC'"
    assert (
        mapping.inject_scope_where_clause(query, scope)
        == "SELECT Id FROM Account WHERE (OwnerId = '005ABC') AND (Name = 'Limit Corp') LIMIT 10"
    )


def test_inject_scope_where_clause_targets_outer_where_not_subquery_where():
    query = (
        "SELECT Id, (SELECT Id FROM Contacts WHERE Email LIKE '%@syncly.com') "
        "FROM Account WHERE Type = 'Customer' LIMIT 10"
    )
    scope = "OwnerId = '005ABC'"
    assert (
        mapping.inject_scope_where_clause(query, scope)
        == (
            "SELECT Id, (SELECT Id FROM Contacts WHERE Email LIKE '%@syncly.com') "
            "FROM Account WHERE (OwnerId = '005ABC') AND (Type = 'Customer') LIMIT 10"
        )
    )


def test_detect_primary_object_name_ignores_from_inside_string_literals():
    query = "SELECT Id FROM Account WHERE Name = 'FROM Contact' LIMIT 10"
    assert mapping.detect_primary_object_name(query) == "Account"


@pytest.mark.asyncio
async def test_apply_rep_to_account_mapping_scope_happy_path(monkeypatch):
    async def fake_scope_fetch(_object_name: str):
        return {
            "objectType": "Account",
            "whereClause": "OwnerId = '005ABC'",
            "mappingField": "OwnerId",
            "syncMethod": "auto",
            "source": "sync_settings.accounts",
        }

    monkeypatch.setattr(
        mapping,
        "get_rep_to_account_mapping_scope",
        fake_scope_fetch,
    )

    scoped_query, metadata = await mapping.apply_rep_to_account_mapping_scope(
        "SELECT Id FROM Account WHERE Industry = 'Tech' LIMIT 5"
    )
    assert (
        scoped_query
        == "SELECT Id FROM Account WHERE (OwnerId = '005ABC') AND (Industry = 'Tech') LIMIT 5"
    )
    assert metadata["objectType"] == "Account"
    assert metadata["mappingField"] == "OwnerId"
    assert metadata["syncMethod"] == "auto"


@pytest.mark.asyncio
async def test_apply_rep_to_account_mapping_scope_requires_detectable_object():
    with pytest.raises(ToolError, match="Unable to detect object"):
        await mapping.apply_rep_to_account_mapping_scope("SELECT Id")
