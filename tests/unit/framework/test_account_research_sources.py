import httpx
import pytest

from tools.research.account_research.sources import (
    _utils,
    news_api,
    opencorporates,
    sec_edgar,
    technology_checker,
    theirstack,
    x_api,
)


class _FakeResponse:
    status_code = 200

    def __init__(self, payload, *, headers=None):  # noqa: ANN001
        self._payload = payload
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        return None

    def json(self):  # noqa: ANN201
        return self._payload


class _FakeAsyncClient:
    def __init__(self, response, *_args, **_kwargs):  # noqa: ANN001
        self._response = response

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *_args) -> None:  # noqa: ANN002
        return None

    async def get(self, *_args, **_kwargs) -> _FakeResponse:  # noqa: ANN002
        return self._response


def test_x_normalizes_handles_and_urls() -> None:
    assert x_api._normalize_x_username("@OpenAI") == "OpenAI"
    assert x_api._normalize_x_username("https://x.com/XDevelopers") == "XDevelopers"
    assert x_api._normalize_x_username("twitter.com/syncly_us") == "syncly_us"
    assert x_api._normalize_x_username("not a valid handle") is None


def test_x_builds_default_recent_search_query() -> None:
    assert x_api._build_recent_search_query("Acme Corp") == '"Acme Corp" -is:retweet lang:en'
    assert (
        x_api._build_recent_search_query("Acme Corp", username="acme")
        == '("Acme Corp" OR from:acme) -is:retweet lang:en'
    )
    assert x_api._build_recent_search_query("", username="acme") == "from:acme -is:retweet lang:en"
    assert x_api._build_recent_search_query('"') == ""
    assert x_api._build_recent_search_query("Acme Corp", query="from:acme product launch") == "from:acme product launch"


def test_opencorporates_redacts_http_error_body() -> None:
    response = httpx.Response(
        401,
        json={"error": "bad token api_token=secret-value", "api_token": "secret-value"},
    )

    message = _utils.redacted_http_error(response, opencorporates._redact_opencorporates_text)

    assert "secret-value" not in message
    assert "[REDACTED]" in message


def test_newsapi_redacts_http_error_body() -> None:
    response = httpx.Response(
        500,
        json={"message": "upstream echoed apiKey=secret-value"},
    )

    message = _utils.redacted_http_error(response, news_api._redact_newsapi_text)

    assert "secret-value" not in message
    assert "[REDACTED]" in message


def test_sec_name_matching_requires_strong_company_match() -> None:
    assert sec_edgar._is_strong_sec_name_match("apple", "Apple Inc.")
    assert not sec_edgar._is_strong_sec_name_match("apple", "Apple Hospitality REIT, Inc.")
    assert sec_edgar._is_strong_sec_name_match("acme holdings", "Acme Holdings Corp")
    assert not sec_edgar._is_strong_sec_name_match("acme holdings", "Acme Corp")
    assert sec_edgar._normalize_sec_company_name("Salesforce.com Inc.") == "salesforce"


@pytest.mark.asyncio
async def test_newsapi_ignores_malformed_articles_and_sources(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        return "news-key"

    response = _FakeResponse(
        {
            "status": "ok",
            "totalResults": 2,
            "articles": [
                "bad-article",
                {
                    "title": "Acme launches",
                    "description": "Acme announced a launch.",
                    "source": None,
                },
            ],
        }
    )

    monkeypatch.setattr(news_api, "resolve_external_api_key", fake_resolve_external_api_key)
    monkeypatch.setattr(
        news_api.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _FakeAsyncClient(response, *args, **kwargs),
    )

    result = await news_api.fetch_company_news_newsapi("Acme")

    assert result["success"] is True
    assert len(result["articles"]) == 1
    assert result["articles"][0]["source"] == {"id": None, "name": None}


@pytest.mark.asyncio
async def test_opencorporates_ignores_malformed_rows_and_rate_limit_header(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        return "oc-key"

    response = _FakeResponse(
        {
            "results": {
                "total_count": 2,
                "companies": [
                    "bad-company",
                    {"company": {"name": "Acme Inc", "jurisdiction_code": "us_de"}},
                ],
            }
        },
        headers={"X-RateLimit-Remaining": "unknown"},
    )

    monkeypatch.setattr(opencorporates, "resolve_external_api_key", fake_resolve_external_api_key)
    monkeypatch.setattr(
        opencorporates.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _FakeAsyncClient(response, *args, **kwargs),
    )

    result = await opencorporates.search_company_opencorporates("Acme")

    assert result["success"] is True
    assert result["total_results"] == 2
    assert result["companies"] == [
        {
            "name": "Acme Inc",
            "company_number": None,
            "jurisdiction": "us_de",
            "incorporation_date": None,
            "company_type": None,
            "status": None,
            "registered_address": None,
            "opencorporates_url": None,
            "registry_url": None,
        }
    ]
    assert result["rate_limit_remaining"] is None


def test_theirstack_normalizes_domains() -> None:
    assert _utils.normalize_domain("https://www.example.com/careers") == "example.com"
    assert _utils.normalize_domain("person@example.co") == "example.co"
    assert _utils.normalize_domain("not a domain") is None


def test_source_utils_preview_text_collapses_and_truncates() -> None:
    assert _utils.preview_text("  hello\n\nworld  ", max_chars=50) == "hello world"
    assert _utils.preview_text("abcdefghij", max_chars=8) == "abcde..."


def test_theirstack_builds_jobs_payload_for_domain_search() -> None:
    payload = theirstack._build_jobs_payload(
        company_name="Acme Corp",
        domain="acme.com",
        job_titles=["Customer Success"],
        keywords=["onboarding platform"],
        locations=["New York, NY"],
        posted_within_days=30,
        limit=500,
    )

    assert payload["company_domain_or"] == ["acme.com"]
    assert "company_name_case_insensitive_or" not in payload
    assert payload["job_title_or"] == ["Customer Success"]
    assert payload["job_description_pattern_or"] == ["(?i)onboarding\\ platform"]
    assert payload["job_location_pattern_or"] == ["New\\ York,\\ NY"]
    assert payload["posted_at_max_age_days"] == 30
    assert "include_total_results" not in payload
    assert payload["limit"] == 100


def test_theirstack_parses_and_summarizes_jobs() -> None:
    jobs = theirstack._parse_jobs(
        [
            {
                "id": 123,
                "job_title": "Senior Customer Success Manager",
                "normalized_title": "Customer Success Manager",
                "final_url": "https://acme.com/careers/123",
                "source_url": "https://www.linkedin.com/jobs/view/123",
                "date_posted": "2026-04-30",
                "discovered_at": "2026-05-01T10:00:00Z",
                "long_location": "New York, NY, US",
                "remote": False,
                "hybrid": True,
                "seniority": "senior",
                "employment_statuses": ["full_time"],
                "salary_string": "$120K-$150K",
                "min_annual_salary_usd": 120000,
                "max_annual_salary_usd": 150000,
                "salary_currency": "USD",
                "technology_slugs": ["salesforce", "zendesk"],
                "description": "Own onboarding and expansion for strategic customers.",
                "company_object": {
                    "name": "Acme",
                    "domain": "acme.com",
                    "industry": "Software",
                    "employee_count": 500,
                },
            },
            {
                "id": 124,
                "job_title": "Support Engineer",
                "normalized_title": "Support Engineer",
                "url": "https://boards.ashbyhq.com/acme/124",
                "source_url": "https://boards.ashbyhq.com/acme/124",
                "short_location": "Remote",
                "remote": True,
                "seniority": "mid_level",
                "employment_statuses": ["full_time"],
                "technology_slugs": ["zendesk"],
                "description": "Support customers.",
                "company": "Acme",
                "company_domain": "acme.com",
            },
        ],
        include_descriptions=False,
    )
    summary = theirstack._summarize_hiring_signals(jobs)

    assert jobs[0]["title"] == "Senior Customer Success Manager"
    assert jobs[0]["company_domain"] == "acme.com"
    assert jobs[0]["source_domain"] == "linkedin.com"
    assert jobs[0]["description_preview"] == "Own onboarding and expansion for strategic customers."
    assert "description" not in jobs[0]
    assert summary["job_count"] == 2
    assert summary["top_technologies"][0] == {"name": "zendesk", "count": 2}
    assert summary["workplace_mix"] == {"hybrid": 1, "remote": 1}


def test_technologychecker_normalizes_domains() -> None:
    assert _utils.normalize_domain("https://www.example.com/path?utm=1") == "example.com"
    assert _utils.normalize_domain("app.example.co:443") == "app.example.co"
    assert _utils.normalize_domain("") is None
    assert _utils.normalize_domain("not a domain") is None


def test_technologychecker_extracts_cached_technologies() -> None:
    technologies = technology_checker._extract_technologies(
        {
            "active_technologies": [
                {
                    "id": 2,
                    "name": "Cloudflare",
                    "category": "CDN",
                    "first_seen": "2024-01-01 00:00:00",
                    "last_seen": "2026-01-01 00:00:00",
                    "subdomain": "EXAMPLE.COM",
                },
                {
                    "id": 3,
                    "name": "HubSpot",
                    "category": "Marketing Automation",
                    "first_seen": "2025-01-01 00:00:00",
                    "last_seen": "2026-01-01 00:00:00",
                    "subdomain": "WWW.EXAMPLE.COM",
                },
            ],
            "historical_technologies": [
                {
                    "id": 4,
                    "name": "Marketo",
                    "category": "Marketing Automation",
                    "first_seen": "2023-01-01 00:00:00",
                    "last_seen": "2024-01-01 00:00:00",
                    "subdomain": "WWW.EXAMPLE.COM",
                }
            ],
        }
    )

    assert technologies["active"][0]["name"] == "Cloudflare"
    assert technologies["historical"][0]["name"] == "Marketo"
    assert technologies["categories"] == [
        {"name": "CDN", "count": 1},
        {"name": "Marketing Automation", "count": 1},
    ]


def test_technologychecker_extracts_live_technologies() -> None:
    technologies = technology_checker._extract_technologies(
        {
            "technologies": [
                {
                    "id": 1115,
                    "slug": "amazon-s3",
                    "name": "Amazon S3",
                    "description": "Object storage.",
                    "confidence": 100,
                    "version": None,
                    "website": "https://aws.amazon.com/s3/",
                    "cpe": None,
                    "categories": [{"id": 705, "slug": "cdn", "name": "CDN"}],
                }
            ]
        }
    )

    assert technologies["active"] == [
        {
            "id": 1115,
            "slug": "amazon-s3",
            "name": "Amazon S3",
            "category": "CDN",
            "description": "Object storage.",
            "confidence": 100,
            "version": None,
            "website": "https://aws.amazon.com/s3/",
            "cpe": None,
        }
    ]
    assert technologies["historical"] == []
    assert technologies["categories"] == [{"name": "CDN", "count": 1}]


def test_technologychecker_estimates_credits() -> None:
    assert technology_checker._credit_estimate(include_company_data=False, used_live_detection=False) == 1
    assert technology_checker._credit_estimate(include_company_data=True, used_live_detection=False) == 2
    assert technology_checker._credit_estimate(include_company_data=True, used_live_detection=True) == 6
