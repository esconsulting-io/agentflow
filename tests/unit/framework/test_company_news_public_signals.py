from tools.research.account_research import company_news


def test_extract_public_signals_normalizes_new_sources() -> None:
    signals = company_news._extract_public_signals(
        web_result={"results": []},
        newsapi_result={
            "success": True,
            "articles": [
                {
                    "title": "Acme launches onboarding product",
                    "description": "Acme announced a new product.",
                    "url": "https://example.com/acme-launch",
                    "published_at": "2026-05-01T10:00:00Z",
                    "source": {"name": "Example News"},
                    "author": "Reporter",
                }
            ],
        },
        x_result={
            "success": True,
            "posts": [
                {
                    "text": "Acme launched a new onboarding program.",
                    "created_at": "2026-05-01T12:00:00Z",
                    "url": "https://x.com/acme/status/1",
                    "author": {"name": "Acme", "username": "acme", "verified": True},
                    "public_metrics": {"reply_count": 1, "retweet_count": 2, "like_count": 3, "quote_count": 4},
                }
            ],
        },
        reddit_result={
            "success": True,
            "posts": [
                {
                    "title": "Anyone using Acme?",
                    "selftext": "Looking for feedback from onboarding teams.",
                    "subreddit": "customersuccess",
                    "author": "cs_lead",
                    "score": 10,
                    "upvote_ratio": 0.9,
                    "num_comments": 4,
                    "created_utc": "2026-05-02T12:00:00",
                    "permalink": "https://reddit.com/r/customersuccess/comments/1",
                    "url": "https://reddit.com/r/customersuccess/comments/1",
                }
            ],
            "sentiment_indicators": {"total_score": 10, "avg_upvote_ratio": 0.9, "total_comments": 4},
        },
        jobs_result={
            "success": True,
            "jobs": [
                {
                    "title": "Customer Success Manager",
                    "date_posted": "2026-04-29",
                    "location": "New York, NY, US",
                    "remote": False,
                    "hybrid": True,
                    "seniority": "senior",
                    "url": "https://acme.com/jobs/1",
                    "source_domain": "acme.com",
                    "technology_slugs": ["salesforce"],
                }
            ],
            "hiring_signals": {"job_count": 1, "top_titles": [{"name": "Customer Success Manager", "count": 1}]},
        },
        tech_result={
            "success": True,
            "active_technologies": [{"name": "Salesforce", "category": "CRM"}],
            "historical_technologies": [],
            "categories": [{"name": "CRM", "count": 1}],
            "used_live_detection": False,
        },
    )

    assert signals["newsapi_articles"][0]["source"] == "Example News"
    assert signals["x_posts"][0]["author"]["username"] == "acme"
    assert signals["reddit_posts"][0]["subreddit"] == "customersuccess"
    assert signals["reddit_summary"]["total_comments"] == 4
    assert signals["job_postings"][0]["title"] == "Customer Success Manager"
    assert signals["job_posting_summary"]["job_count"] == 1
    assert signals["technology_stack"]["active_technologies"] == [{"name": "Salesforce", "category": "CRM"}]
    assert signals["signal_errors"] == []


def test_extract_public_signals_keeps_source_errors_out_of_signal_lists() -> None:
    signals = company_news._extract_public_signals(
        web_result=ValueError("PERPLEXITY_API_KEY not found in environment variables"),
        newsapi_result={"success": False, "error": "NEWSAPI_API_KEY not configured in settings"},
        x_result={"success": False, "error": "X_BEARER_TOKEN is not configured"},
        reddit_result={"success": False, "error": "Reddit API credentials not configured"},
        jobs_result={"success": False, "error": "THEIRSTACK_API_KEY is not configured"},
        tech_result={"success": False, "error": "TECHNOLOGYCHECKER_API_KEY is not configured"},
    )

    assert signals["newsapi_articles"] == []
    assert signals["x_posts"] == []
    assert signals["reddit_posts"] == []
    assert signals["job_postings"] == []
    assert signals["technology_stack"] == {}
    assert signals["signal_errors"] == [
        {"source": "web_search", "error": "PERPLEXITY_API_KEY not found in environment variables"},
        {"source": "newsapi", "error": "NEWSAPI_API_KEY not configured in settings"},
        {"source": "x", "error": "X_BEARER_TOKEN is not configured"},
        {"source": "reddit", "error": "Reddit API credentials not configured"},
        {"source": "job_postings", "error": "THEIRSTACK_API_KEY is not configured"},
        {"source": "technology_stack", "error": "TECHNOLOGYCHECKER_API_KEY is not configured"},
    ]


def test_build_synthesis_input_includes_public_signal_sections() -> None:
    text = company_news._build_synthesis_input(
        "Acme",
        web_result={"results": []},
        sec_filings=[],
        public_signals={
            "newsapi_articles": [
                {
                    "title": "Acme launches onboarding product",
                    "description": "Acme announced a new product.",
                    "url": "https://example.com/acme-launch",
                    "published_at": "2026-05-01T10:00:00Z",
                    "source": "Example News",
                }
            ],
            "x_posts": [
                {
                    "text": "Acme announced a launch.",
                    "created_at": "2026-05-01T12:00:00Z",
                    "url": "https://x.com/acme/status/1",
                    "author": {"username": "acme"},
                }
            ],
            "reddit_posts": [
                {
                    "title": "Anyone using Acme?",
                    "selftext": "Looking for feedback.",
                    "subreddit": "customersuccess",
                    "score": 10,
                    "num_comments": 4,
                    "created_at": "2026-05-02T12:00:00",
                    "permalink": "https://reddit.com/r/customersuccess/comments/1",
                }
            ],
            "reddit_summary": {"total_score": 10},
            "job_postings": [
                {
                    "title": "Support Engineer",
                    "location": "Remote",
                    "remote": True,
                    "date_posted": "2026-04-30",
                    "source_domain": "ashbyhq.com",
                    "technology_slugs": ["zendesk"],
                    "url": "https://jobs.ashbyhq.com/acme/1",
                }
            ],
            "job_posting_summary": {"job_count": 1},
            "technology_stack": {
                "active_technologies": [{"name": "Zendesk", "category": "Customer Support"}],
            },
            "signal_errors": [{"source": "newsapi", "error": "NEWSAPI_API_KEY not configured in settings"}],
        },
    )

    assert "## NewsAPI Articles" in text
    assert "## Public X Posts" in text
    assert "## Reddit Discussions" in text
    assert "## Reddit Discussion Summary" in text
    assert "## Public Job Postings (Hiring Signals)" in text
    assert "## Job Posting Summary" in text
    assert "## Technology Stack Signals" in text
    assert "## Unavailable Sources" in text
    assert "Acme launches onboarding product" in text
    assert "Acme announced a launch." in text
    assert "Anyone using Acme?" in text
    assert "Support Engineer" in text
    assert "Zendesk (Customer Support)" in text
    assert "NEWSAPI_API_KEY not configured" in text


def test_build_synthesis_input_caps_verbose_source_text() -> None:
    text = company_news._build_synthesis_input(
        "Acme",
        web_result={"results": ["A" * 10_000 for _ in range(30)]},
        sec_filings=[],
    )

    assert len(text) <= company_news.SYNTHESIS_INPUT_MAX_CHARS
    assert "Research data for Acme" in text
    assert "Research data truncated" in text
