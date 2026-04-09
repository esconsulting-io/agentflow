"""SEC EDGAR API integration for company financial filings.

Official SEC EDGAR API documentation: https://www.sec.gov/edgar/sec-api-documentation
Rate limit: 10 requests per second (enforced via User-Agent header)
Completely free, no API key required.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

SEC_USER_AGENT = "Syncly AgentFlow Research Tool admin@syncly.com"
SEC_BASE_URL = "https://data.sec.gov"


@tool(
    agent="ResearchAgent",
    label="Fetch SEC Filings",
    tags=["research", "sec", "edgar", "filings", "financials", "10-k", "10-q"],
    group="Account Research",
    icon="sec_seal",
)
async def fetch_company_filings_sec(
    company_name: str | None = None,
    stock_ticker: str | None = None,
    cik: str | None = None,
    lookback_days: int = 365,
    filing_types: list[str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Fetch company financial filings from SEC EDGAR (10-K, 10-Q, 8-K, etc.).

    Args:
        company_name: Company name to search for
        stock_ticker: Stock ticker symbol (preferred)
        cik: Central Index Key - SEC's unique identifier
        lookback_days: How many days back to search for filings
        filing_types: List of filing types (e.g., ['10-K', '10-Q', '8-K'])
        timeout: Request timeout in seconds

    Returns:
        dict with SEC filings data
    """
    start_time = datetime.now(timezone.utc)

    if not filing_types:
        filing_types = ["10-K", "10-Q", "8-K", "DEF 14A"]

    try:
        logger.info(f"Fetching SEC EDGAR filings for company={company_name}, ticker={stock_ticker}, cik={cik}")

        # Step 1: If we don't have CIK, search for it
        if not cik:
            if stock_ticker:
                cik = await _search_cik_by_ticker(stock_ticker, timeout)
            elif company_name:
                cik = await _search_cik_by_name(company_name, timeout)
            else:
                return {
                    "success": False,
                    "error": "Must provide company_name, stock_ticker, or cik",
                    "source": "SEC EDGAR",
                }

        if not cik:
            return {
                "success": False,
                "error": f"Could not find CIK for company={company_name}, ticker={stock_ticker}",
                "source": "SEC EDGAR",
            }

        # Step 2: Fetch company submissions
        submissions_url = f"{SEC_BASE_URL}/submissions/CIK{cik.zfill(10)}.json"

        await _rate_limit()
        async with httpx.AsyncClient(timeout=timeout) as client:
            headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
            response = await client.get(submissions_url, headers=headers)
            response.raise_for_status()
            data = response.json()

        # Step 3: Parse and filter filings
        filings = _parse_sec_filings(data, filing_types, lookback_days)

        return {
            "success": True,
            "source": "SEC EDGAR",
            "company_name": data.get("name"),
            "cik": cik,
            "sic": data.get("sic"),
            "sic_description": data.get("sicDescription"),
            "filings": filings,
            "company_info": {
                "ein": data.get("ein"),
                "fiscal_year_end": data.get("fiscalYearEnd"),
                "state_of_incorporation": data.get("stateOfIncorporation"),
                "business_address": data.get("addresses", {}).get("business"),
            },
            "items_count": len(filings),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as e:
        error_msg = f"HTTP {e.response.status_code}: {str(e)}"
        logger.warning(f"SEC EDGAR HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "SEC EDGAR",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except Exception as e:
        logger.error(f"SEC EDGAR fetch failed: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "source": "SEC EDGAR",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }


async def _search_cik_by_ticker(ticker: str, timeout: float) -> str | None:
    """Search for CIK using stock ticker."""
    try:
        # Fixed: Use www.sec.gov instead of data.sec.gov
        url = "https://www.sec.gov/files/company_tickers.json"
        await _rate_limit()
        async with httpx.AsyncClient(timeout=timeout) as client:
            headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            tickers = response.json()

        ticker_upper = ticker.upper()
        for entry in tickers.values():
            if entry.get("ticker", "").upper() == ticker_upper:
                return str(entry.get("cik_str"))

        logger.warning(f"Could not find CIK for ticker: {ticker}")
        return None

    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.error(f"Failed to search CIK by ticker: {str(e)}")
        return None


async def _search_cik_by_name(company_name: str, timeout: float) -> str | None:
    """Search for CIK using company name."""
    try:
        # Fixed: Use www.sec.gov instead of data.sec.gov
        url = "https://www.sec.gov/files/company_tickers.json"
        await _rate_limit()
        async with httpx.AsyncClient(timeout=timeout) as client:
            headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            tickers = response.json()

        company_lower = company_name.lower()
        for entry in tickers.values():
            entry_title = entry.get("title", "").lower()
            if company_lower in entry_title or entry_title in company_lower:
                logger.info(f"Found CIK match: {entry.get('title')} (CIK: {entry.get('cik_str')})")
                return str(entry.get("cik_str"))

        logger.warning(f"Could not find CIK for company: {company_name}")
        return None

    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.error(f"Failed to search CIK by name: {str(e)}")
        return None


def _parse_sec_filings(data: dict[str, Any], filing_types: list[str], lookback_days: int) -> list[dict[str, Any]]:
    """Parse and filter SEC filings from submissions data."""
    filings = []
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=lookback_days)

    recent_filings = data.get("filings", {}).get("recent", {})

    # SEC provides parallel arrays for filing data
    accession_numbers = recent_filings.get("accessionNumber", [])
    filing_dates = recent_filings.get("filingDate", [])
    forms = recent_filings.get("form", [])
    primary_documents = recent_filings.get("primaryDocument", [])

    # Iterate through all filings
    for i in range(len(forms)):
        form_type = forms[i]
        filing_date_str = filing_dates[i] if i < len(filing_dates) else None

        # Filter by filing type
        if form_type not in filing_types:
            continue

        # Filter by date
        if filing_date_str:
            try:
                filing_date = datetime.strptime(filing_date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if filing_date < cutoff_date:
                    continue
            except ValueError:
                pass

        # Build filing URL
        accession = accession_numbers[i] if i < len(accession_numbers) else ""
        accession_no_dashes = accession.replace("-", "")
        cik = data.get("cik")
        primary_doc = primary_documents[i] if i < len(primary_documents) else ""

        filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession_no_dashes}/{primary_doc}"

        filings.append(
            {
                "form_type": form_type,
                "filing_date": filing_date_str,
                "accession_number": accession,
                "filing_url": filing_url,
            }
        )

    # Sort by filing date (most recent first)
    filings.sort(key=lambda x: x.get("filing_date", ""), reverse=True)
    return filings


# Rate limiting helper (SEC allows 10 requests/second)
_last_request_time: float = 0.0
_min_request_interval: float = 0.1  # 100ms = 10 requests/second


async def _rate_limit():
    """Enforce SEC rate limit of 10 requests per second."""
    global _last_request_time
    now = datetime.now(timezone.utc).timestamp()
    elapsed = now - _last_request_time

    if elapsed < _min_request_interval:
        await asyncio.sleep(_min_request_interval - elapsed)

    _last_request_time = datetime.now(timezone.utc).timestamp()
