"""Dashboard request configuration without replay imports or dotenv side effects."""

import os


def dashboard_api_base(api_base: str | None = None) -> str:
    """Return the evals dashboard API base URL from ``api_base`` or ``EVALS_DASHBOARD_URL``."""
    base = api_base or os.environ.get("EVALS_DASHBOARD_URL")
    if not base:
        raise RuntimeError("Set EVALS_DASHBOARD_URL (or pass the dashboard API base) to reach the evals dashboard.")
    return base.rstrip("/")


def build_dashboard_headers(*, content_type: bool = False) -> dict[str, str]:
    """Build dashboard request headers, including auth and Cloudflare Access credentials when configured."""
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = "application/json"

    evals_token = os.environ.get("EVALS_API_TOKEN")
    if evals_token:
        headers["Authorization"] = f"Bearer {evals_token}"

    cf_client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    cf_client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if cf_client_id and cf_client_secret:
        headers["CF-Access-Client-Id"] = cf_client_id
        headers["CF-Access-Client-Secret"] = cf_client_secret
    return headers
