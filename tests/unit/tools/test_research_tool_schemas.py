import inspect

import pytest

from tools.research.account_research.activity_timeline import get_account_activity_timeline
from tools.research.account_research.sources.news_api import get_company_news_newsapi
from tools.research.account_research.sources.opencorporates import search_company_opencorporates
from tools.research.account_research.sources.reddit import search_company_reddit
from tools.research.account_research.sources.sec_edgar import get_company_filings_sec
from tools.research.account_research.sources.technology_checker import get_company_technology_stack
from tools.research.account_research.sources.theirstack import search_company_job_postings
from tools.research.account_research.sources.x_api import search_company_x_mentions
from tools.research.deep_research import deep_research

pytestmark = pytest.mark.unit


def _properties(wrapped_tool):
    return wrapped_tool.get().input_schema_openai["properties"]


def test_research_source_schemas_expose_provider_enums() -> None:
    news_props = _properties(get_company_news_newsapi)
    reddit_props = _properties(search_company_reddit)
    tech_props = _properties(get_company_technology_stack)
    timeline_props = _properties(get_account_activity_timeline)

    assert news_props["sort_by"]["enum"] == ["relevancy", "popularity", "publishedAt"]
    assert reddit_props["time_filter"]["enum"] == ["hour", "day", "week", "month", "year", "all"]
    assert "breaking chatter" in reddit_props["time_filter"]["description"]
    assert reddit_props["sort"]["enum"] == ["relevance", "hot", "top", "new", "comments"]
    assert "breaking chatter" in reddit_props["sort"]["description"]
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


def test_deep_research_schema_only_exposes_user_relevant_size_controls() -> None:
    schema = deep_research.get().input_schema_openai
    properties = set(schema["properties"])

    assert properties >= {"query", "max_iterations", "sources_per_iteration"}
    assert not (properties & {"use_planning", "use_reflection", "quality_threshold", "include_citations"})
    assert set(schema["required"]) == {"query"}
    assert "completion quality threshold is fixed at DEFAULT_RESEARCH_QUALITY_THRESHOLD" in inspect.getdoc(
        deep_research
    )
    assert schema["properties"]["max_iterations"]["default"] == 3
    assert "default 3" in schema["properties"]["max_iterations"]["description"]
    assert schema["properties"]["sources_per_iteration"]["default"] == 3
    assert "default 3" in schema["properties"]["sources_per_iteration"]["description"]


def test_research_source_schemas_do_not_expose_transport_timeouts() -> None:
    source_tools = [
        get_company_news_newsapi,
        search_company_x_mentions,
        search_company_reddit,
        get_company_filings_sec,
        search_company_job_postings,
        get_company_technology_stack,
        search_company_opencorporates,
    ]

    for source_tool in source_tools:
        # HTTP timeout budgets are internal source constants; the model should not tune transport behavior.
        assert "timeout" not in _properties(source_tool)


def test_research_source_descriptions_document_failure_contract() -> None:
    source_tools = [
        get_company_news_newsapi,
        search_company_x_mentions,
        search_company_reddit,
        get_company_filings_sec,
        search_company_job_postings,
        get_company_technology_stack,
        search_company_opencorporates,
    ]

    for source_tool in source_tools:
        description = source_tool.get().description
        assert '{"success": false, "error": <reason>}' in description
        assert "do not retry configuration or quota errors" in description


def test_x_mentions_description_documents_targeting_contract_and_query_example() -> None:
    description = search_company_x_mentions.get().description

    assert "Provide at least one of company_name, username, or query" in description
    assert '"Acme Corp" -is:retweet lang:en' in description
