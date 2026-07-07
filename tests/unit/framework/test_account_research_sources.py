import httpx
import pytest

from tools.research.account_research.sources import (
    _utils,
    news_api,
    opencorporates,
    reddit,
    sec_edgar,
    technology_checker,
    theirstack,
    x_api,
)
from tools.research.account_research.sources._utils import finite_json_number, json_int
from tools.research.validation import require_domain


class _FakeResponse:
    status_code = 200

    def __init__(self, payload, *, headers=None):  # noqa: ANN001
        self._payload = payload
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        return None

    def json(self):  # noqa: ANN201
        return self._payload


class _FakeHTTPStatusResponse:
    def __init__(self, status_code, payload):  # noqa: ANN001
        self.status_code = status_code
        self._payload = payload
        self.request = httpx.Request("GET", "https://provider.example/test")

    def raise_for_status(self) -> None:
        response = httpx.Response(self.status_code, json=self._payload, request=self.request)
        raise httpx.HTTPStatusError("provider error", request=self.request, response=response)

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


class _RaisingAsyncClient:
    """AsyncClient stub whose request methods raise the configured exception."""

    def __init__(self, exc: BaseException, *_args, **_kwargs):  # noqa: ANN001
        self._exc = exc

    async def __aenter__(self) -> "_RaisingAsyncClient":
        return self

    async def __aexit__(self, *_args) -> None:  # noqa: ANN002
        return None

    async def get(self, *_args, **_kwargs):  # noqa: ANN201
        raise self._exc

    async def post(self, *_args, **_kwargs):  # noqa: ANN201
        raise self._exc


def _http_status_error(status_code, payload):  # noqa: ANN001, ANN201
    request = httpx.Request("GET", "https://provider.example/test")
    response = httpx.Response(status_code, json=payload, request=request)
    return httpx.HTTPStatusError("provider error", request=request, response=response)


def test_x_extracts_username_from_handles_and_urls() -> None:
    assert x_api._x_username_from_handle_or_url("@OpenAI") == "OpenAI"
    assert x_api._x_username_from_handle_or_url("https://x.com/XDevelopers") == "XDevelopers"
    assert x_api._x_username_from_handle_or_url("twitter.com/syncly_us") == "syncly_us"
    assert x_api._x_username_from_handle_or_url("not a valid handle") is None


def test_x_builds_default_recent_search_query() -> None:
    assert x_api._build_recent_search_query("Acme Corp") == '"Acme Corp" -is:retweet lang:en'
    assert (
        x_api._build_recent_search_query("Acme Corp", username="acme")
        == '("Acme Corp" OR from:acme) -is:retweet lang:en'
    )
    assert x_api._build_recent_search_query("", username="acme") == "from:acme -is:retweet lang:en"
    assert x_api._build_recent_search_query('"') == ""
    assert x_api._build_recent_search_query("Acme Corp", query="from:acme product launch") == "from:acme product launch"


@pytest.mark.asyncio
async def test_x_mentions_accepts_query_without_company_name(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> None:
        return None

    monkeypatch.setattr(_utils, "resolve_external_api_key", fake_resolve_external_api_key)

    result = await x_api.search_company_x_mentions(query="from:acme product launch")

    assert result["success"] is False
    assert result["error"] == "X bearer token is not configured"
    assert result["source"] == "X"
    assert isinstance(result["duration_seconds"], float)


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


def test_source_http_error_formatters_redact_provider_messages() -> None:
    x_message = _utils.format_source_http_error(
        _http_status_error(400, {"detail": "bad request api_key=secret-value"}),
        status_messages=x_api._X_STATUS_MESSAGES,
    )
    theirstack_message = _utils.format_source_http_error(
        _http_status_error(400, {"detail": "bad request token=secret-value"}),
        status_messages=theirstack._THEIRSTACK_STATUS_MESSAGES,
    )
    technology_message = _utils.format_source_http_error(
        _http_status_error(400, {"message": "bad request secret=secret-value"}),
        status_messages=technology_checker._TECHNOLOGYCHECKER_STATUS_MESSAGES,
        message_keys=("message", "error", "detail"),
    )

    for message in (x_message, theirstack_message, technology_message):
        assert "secret-value" not in message
        assert "[REDACTED]" in message


@pytest.mark.asyncio
async def test_technologychecker_get_data_preserves_http_error_shape() -> None:
    client = _FakeAsyncClient(_FakeHTTPStatusResponse(429, {"message": "No credits remaining"}))

    data, error = await technology_checker._get_data(client, "/v1/domain/example.com")

    assert data is None
    assert error == {
        "status_code": 429,
        "error": "TechnologyChecker rate limit or credit limit exceeded: No credits remaining",
    }


def test_sec_name_matching_requires_strong_company_match() -> None:
    assert sec_edgar._is_strong_sec_name_match("apple", "Apple Inc.")
    assert not sec_edgar._is_strong_sec_name_match("apple", "Apple Hospitality REIT, Inc.")
    assert sec_edgar._is_strong_sec_name_match("acme holdings", "Acme Holdings Corp")
    assert not sec_edgar._is_strong_sec_name_match("acme holdings", "Acme Corp")
    assert sec_edgar._normalize_sec_company_name("Salesforce.com Inc.") == "salesforce"


def test_sec_filing_type_validation_rejects_typos_with_allowed_values() -> None:
    with pytest.raises(ValueError) as excinfo:
        sec_edgar._validate_sec_filing_types(["10K"])

    assert "Invalid filing_types: 10K" in str(excinfo.value)
    assert "10-K" in str(excinfo.value)
    assert "S-1" in str(excinfo.value)


def test_sec_filing_type_validation_allows_registration_forms() -> None:
    assert sec_edgar._validate_sec_filing_types(["S-1"]) == ["S-1"]


@pytest.mark.asyncio
async def test_sec_returns_error_for_invalid_filing_types_without_empty_success() -> None:
    result = await sec_edgar._fetch_company_filings_sec_impl(cik="320193", filing_types=["10K"])

    assert result["success"] is False
    assert "Invalid filing_types: 10K" in result["error"]
    assert "10-K" in result["error"]


@pytest.mark.asyncio
async def test_sec_reports_invalid_filing_types_before_company_lookup(monkeypatch) -> None:
    async def fake_search_cik_by_name(_company_name: str):  # noqa: ANN202
        raise AssertionError("company lookup should not run before filing_types validation")

    monkeypatch.setattr(sec_edgar, "_search_cik_by_name", fake_search_cik_by_name)

    result = await sec_edgar._fetch_company_filings_sec_impl(company_name="Acme", filing_types=["10K"])

    assert result["success"] is False
    assert "Invalid filing_types: 10K" in result["error"]


@pytest.mark.asyncio
async def test_sec_success_payload_includes_applied_filing_type_filter(monkeypatch) -> None:
    response = _FakeResponse(
        {
            "name": "ACME INC",
            "cik": "320193",
            "filings": {
                "recent": {
                    "accessionNumber": ["0000320193-26-000001", "0000320193-26-000002"],
                    "filingDate": ["2099-01-01", "2099-01-01"],
                    "form": ["S-1", "10-K"],
                    "primaryDocument": ["s1.htm", "10k.htm"],
                }
            },
        }
    )
    monkeypatch.setattr(sec_edgar.httpx, "AsyncClient", lambda *_args, **_kwargs: _FakeAsyncClient(response))

    result = await sec_edgar._fetch_company_filings_sec_impl(cik="320193", filing_types=["S-1"], lookback_days=3650)

    assert result["success"] is True
    assert result["filing_types_applied"] == ["S-1"]
    assert result["items_count"] == 1
    assert result["filings"][0]["form_type"] == "S-1"
    assert all(filing["form_type"] != "10-K" for filing in result["filings"])


@pytest.mark.asyncio
async def test_sec_ambiguous_company_name_suggests_ticker_or_cik(monkeypatch) -> None:
    async def fake_search_cik_by_name(_company_name: str):  # noqa: ANN202
        return sec_edgar._AMBIGUOUS_CIK_MATCH

    monkeypatch.setattr(sec_edgar, "_search_cik_by_name", fake_search_cik_by_name)

    result = await sec_edgar._fetch_company_filings_sec_impl(company_name="Acme")

    assert result["success"] is False
    assert result["error"] == "Multiple SEC registrants match 'Acme'; retry with stock_ticker or cik."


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

    monkeypatch.setattr(_utils, "resolve_external_api_key", fake_resolve_external_api_key)
    monkeypatch.setattr(
        news_api.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _FakeAsyncClient(response, *args, **kwargs),
    )

    result = await news_api.get_company_news_newsapi("Acme")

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


@pytest.mark.asyncio
async def test_opencorporates_rejects_blank_company_before_client(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        raise AssertionError("API key lookup should not run for invalid company names")

    monkeypatch.setattr(opencorporates, "resolve_external_api_key", fake_resolve_external_api_key)

    result = await opencorporates.search_company_opencorporates("")

    assert result["success"] is False
    assert result["error"] == "company_name is required"


@pytest.mark.asyncio
async def test_opencorporates_rejects_invalid_limit_before_client(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        raise AssertionError("API key lookup should not run for invalid limits")

    monkeypatch.setattr(opencorporates, "resolve_external_api_key", fake_resolve_external_api_key)

    result = await opencorporates.search_company_opencorporates("Acme", max_results=0)

    assert result["success"] is False
    assert result["error"] == "max_results must be between 1 and 100"


@pytest.mark.asyncio
async def test_opencorporates_rejects_invalid_jurisdiction_before_client(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        raise AssertionError("API key lookup should not run for invalid jurisdiction")

    monkeypatch.setattr(opencorporates, "resolve_external_api_key", fake_resolve_external_api_key)

    result = await opencorporates.search_company_opencorporates("Acme", jurisdiction=" us_de ")

    assert result["success"] is False
    assert result["error"] == "jurisdiction must be an OpenCorporates code like us_de or gb"


def test_research_domain_validator_accepts_bare_domains_only() -> None:
    assert require_domain("example.com") == "example.com"
    assert require_domain("Example.COM") == "example.com"
    with pytest.raises(ValueError, match="bare domain"):
        require_domain("https://www.example.com/careers")
    with pytest.raises(ValueError, match="bare domain"):
        require_domain("example.com/careers")
    with pytest.raises(ValueError, match="bare domain"):
        require_domain("person@example.co")
    with pytest.raises(ValueError, match="bare domain"):
        require_domain("not a domain")


def test_theirstack_extracts_source_domains_from_urls() -> None:
    assert _utils.domain_from_url("https://www.example.com/careers") == "example.com"
    assert _utils.domain_from_url("example.com/careers") == "example.com"
    assert _utils.domain_from_url("person@example.co") is None
    assert _utils.domain_from_url("not a domain") is None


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
        limit=100,
    )

    assert payload["company_domain_or"] == ["acme.com"]
    assert "company_name_case_insensitive_or" not in payload
    assert payload["job_title_or"] == ["Customer Success"]
    assert payload["job_description_pattern_or"] == ["(?i)onboarding\\ platform"]
    assert payload["job_location_pattern_or"] == ["New\\ York,\\ NY"]
    assert payload["posted_at_max_age_days"] == 30
    assert "include_total_results" not in payload
    assert payload["limit"] == 100


def test_theirstack_rejects_invalid_numeric_inputs() -> None:
    with pytest.raises(ValueError, match="posted_within_days must be an integer"):
        theirstack._build_jobs_payload(
            company_name="Acme Corp",
            domain=None,
            job_titles=None,
            keywords=None,
            locations=None,
            posted_within_days="not-a-number",
            limit=25,
        )

    with pytest.raises(ValueError, match="limit must be between 1 and 100"):
        theirstack._build_jobs_payload(
            company_name="Acme Corp",
            domain=None,
            job_titles=None,
            keywords=None,
            locations=None,
            posted_within_days=90,
            limit=500,
        )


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


def test_technologychecker_extracts_domains_from_urls() -> None:
    assert _utils.domain_from_url("https://www.example.com/path?utm=1") == "example.com"
    assert _utils.domain_from_url("app.example.co:443") == "app.example.co"
    assert _utils.domain_from_url("") is None
    assert _utils.domain_from_url("not a domain") is None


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


def test_provider_json_number_helpers_tolerate_malformed_values() -> None:
    assert json_int(None) == 0
    assert json_int(7) == 7
    assert json_int("7") == 0
    assert finite_json_number(0.98) == 0.98
    assert finite_json_number("not-a-number") is None
    assert reddit._format_created_utc("not-a-timestamp") is None
    assert reddit._format_permalink(None) is None
    assert reddit._format_permalink("/r/sales/comments/1") == "https://reddit.com/r/sales/comments/1"


def test_source_failure_builds_canonical_payload_with_extras() -> None:
    payload = _utils.source_failure("NewsAPI", "boom", status_code=502, domain="acme.com")

    assert payload == {
        "success": False,
        "error": "boom",
        "source": "NewsAPI",
        "status_code": 502,
        "domain": "acme.com",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "kwargs", "fake_resolve_value", "expected_source"),
    [
        (news_api, {"company_name": "Acme"}, "news-key", "NewsAPI"),
        (
            opencorporates,
            {"company_name": "Acme"},
            "oc-key",
            "OpenCorporates",
        ),
        (x_api, {"company_name": "Acme"}, "x-token", "X"),
    ],
    ids=["newsapi", "opencorporates", "x"],
)
async def test_sources_return_structured_failure_on_transport_error(
    monkeypatch,
    module,  # noqa: ANN001
    kwargs,  # noqa: ANN001
    fake_resolve_value,  # noqa: ANN001
    expected_source,  # noqa: ANN001
) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        return fake_resolve_value

    if module in {news_api, x_api}:
        monkeypatch.setattr(_utils, "resolve_external_api_key", fake_resolve_external_api_key)
    else:
        monkeypatch.setattr(module, "resolve_external_api_key", fake_resolve_external_api_key)
    transport_exc = httpx.ConnectError("connection refused token=secret-value")
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _RaisingAsyncClient(transport_exc, *args, **kwargs),
    )

    if module is news_api:
        result = await module.get_company_news_newsapi(**kwargs)
    elif module is opencorporates:
        result = await module.search_company_opencorporates(**kwargs)
    elif module is x_api:
        result = await module.search_company_x_mentions(**kwargs)
    else:
        raise AssertionError(f"unhandled module {module}")

    assert result["success"] is False
    assert result["source"] == expected_source
    assert "secret-value" not in result["error"]
    assert "ConnectError" in result["error"]


@pytest.mark.asyncio
async def test_sources_return_structured_failure_on_json_decode_error(monkeypatch) -> None:
    async def fake_resolve_external_api_key(_provider: str) -> str:
        return "news-key"

    class _BadJsonResponse(_FakeResponse):
        def json(self):  # noqa: ANN201
            raise ValueError("malformed json apiKey=secret-value")

    response = _BadJsonResponse({})

    monkeypatch.setattr(_utils, "resolve_external_api_key", fake_resolve_external_api_key)
    monkeypatch.setattr(
        news_api.httpx,
        "AsyncClient",
        lambda *args, **kwargs: _FakeAsyncClient(response, *args, **kwargs),
    )

    result = await news_api.get_company_news_newsapi("Acme")

    assert result["success"] is False
    assert result["source"] == "NewsAPI"
    assert "secret-value" not in result["error"]
    assert "ValueError" in result["error"]
