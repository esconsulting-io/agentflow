import pytest

from tools.research.account_research.activity_timeline import get_account_activity_timeline
from tools.research.account_research.sources.news_api import fetch_company_news_newsapi
from tools.research.account_research.sources.reddit import search_company_reddit
from tools.research.account_research.sources.technology_checker import get_company_technology_stack
from tools.research.account_research.sources.x_api import search_company_x_mentions

pytestmark = pytest.mark.unit


def _properties(wrapped_tool):
    return wrapped_tool.get().input_schema_openai["properties"]


def test_research_source_schemas_expose_provider_enums() -> None:
    news_props = _properties(fetch_company_news_newsapi)
    reddit_props = _properties(search_company_reddit)
    tech_props = _properties(get_company_technology_stack)
    timeline_props = _properties(get_account_activity_timeline)

    assert news_props["sort_by"]["enum"] == ["relevancy", "popularity", "publishedAt"]
    assert reddit_props["time_filter"]["enum"] == ["hour", "day", "week", "month", "year", "all"]
    assert reddit_props["sort"]["enum"] == ["relevance", "hot", "top", "new", "comments"]
    assert tech_props["live_mode"]["enum"] == ["fetch", "browser"]
    assert timeline_props["types"]["anyOf"][0]["items"]["enum"] == ["email", "meeting"]
    assert timeline_props["types"]["anyOf"][0]["minItems"] == 1
    assert timeline_props["types"]["anyOf"][0]["maxItems"] == 2
    assert timeline_props["days"]["minimum"] == 1
    assert timeline_props["days"]["maximum"] == 365


def test_x_mentions_schema_allows_query_or_username_without_company_name() -> None:
    schema = search_company_x_mentions.get().input_schema_openai

    assert "company_name" not in schema["required"]
    assert schema["properties"]["company_name"]["default"] is None
