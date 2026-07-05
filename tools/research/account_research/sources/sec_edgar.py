"""SEC EDGAR API integration for company financial filings.

Official SEC EDGAR API documentation: https://www.sec.gov/edgar/sec-api-documentation
Rate limit: 10 requests per second (enforced via User-Agent header)
Completely free, no API key required.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import re
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from tools.research.account_research.sources._utils import (
    redact_transport_error,
    source_failure,
)
from tools.research.validation import require_int_range

logger = get_logger()

SEC_USER_AGENT = "Syncly AgentFlow Research Tool admin@syncly.com"
SEC_BASE_URL = "https://data.sec.gov"
SEC_REQUEST_TIMEOUT_SECONDS = 30.0
SEC_MAX_LOOKBACK_DAYS = 3650
SEC_DEFAULT_FILING_TYPES = ["10-K", "10-Q", "8-K", "DEF 14A"]
SecLookbackDays = Annotated[int, Field(ge=1, le=SEC_MAX_LOOKBACK_DAYS)]
SecFilingType = Literal[
    "1-A",
    "1-K",
    "1-SA",
    "1-U",
    "3",
    "4",
    "5",
    "6-K",
    "8-K",
    "8-K/A",
    "10",
    "10-K",
    "10-K/A",
    "10-Q",
    "10-Q/A",
    "11-K",
    "13F-HR",
    "20-F",
    "20-F/A",
    "40-F",
    "40-F/A",
    "424B2",
    "424B3",
    "424B4",
    "425",
    "485BPOS",
    "497",
    "ARS",
    "CORRESP",
    "DEF 14A",
    "DEFA14A",
    "DEFM14A",
    "F-1",
    "F-1/A",
    "F-3",
    "F-3/A",
    "F-4",
    "F-4/A",
    "F-6",
    "F-6/A",
    "N-CSR",
    "N-CSRS",
    "PRE 14A",
    "PREC14A",
    "PREM14A",
    "S-1",
    "S-1/A",
    "S-3",
    "S-3/A",
    "S-4",
    "S-4/A",
    "S-8",
    "S-8/A",
    "SC 13D",
    "SC 13D/A",
    "SC 13G",
    "SC 13G/A",
    "SC TO-I",
    "SC TO-T",
    "SD",
]
SEC_ALLOWED_FILING_TYPES = frozenset(SecFilingType.__args__)


class _AmbiguousCikMatch:
    pass


_AMBIGUOUS_CIK_MATCH = _AmbiguousCikMatch()
_SEC_COMPANY_SUFFIXES = {
    "co",
    "com",
    "company",
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "ltd",
    "limited",
    "llc",
    "plc",
}
_SEC_NAME_TOKEN_RE = re.compile(r"[a-z0-9]+")


@tool(
    agent="ResearchAgent",
    label="Get SEC Filings",
    description=(
        'Fetch company financial filings from SEC EDGAR. On failure returns {"success": false, '
        '"error": <reason>}; do not retry configuration or quota errors.'
    ),
    tags=["research", "sec", "edgar", "filings", "financials", "10-k", "10-q"],
    group="Account Research",
    icon="sec_seal",
)
async def get_company_filings_sec(
    company_name: str | None = None,
    stock_ticker: str | None = None,
    cik: str | None = None,
    company_domain: str | None = None,
    lookback_days: SecLookbackDays = 365,
    filing_types: list[SecFilingType] | None = None,
) -> dict[str, Any]:
    """
    Fetch company financial filings from SEC EDGAR (10-K, 10-Q, 8-K, etc.). On
    failure returns {"success": false, "error": <reason>}; do not retry
    configuration or quota errors.

    Args:
        company_name: Company name to search for
        stock_ticker: Stock ticker symbol (preferred)
        cik: Central Index Key - SEC's unique identifier
        company_domain: Company website domain, used only as a confidence hint for diagnostics
        lookback_days: How many days back to search for filings (max 3650)
        filing_types: List of filing types. Defaults to ['10-K', '10-Q', '8-K', 'DEF 14A'].
            Validated before SEC lookup, so malformed filters are reported before company-name resolution.

    Returns:
        dict with SEC filings data. On failure returns
        {"success": false, "error": <reason>}; do not retry configuration or quota errors.
    """
    return await _fetch_company_filings_sec_impl(
        company_name=company_name,
        stock_ticker=stock_ticker,
        cik=cik,
        company_domain=company_domain,
        lookback_days=lookback_days,
        filing_types=filing_types,
    )


async def _fetch_company_filings_sec_impl(
    company_name: str | None = None,
    stock_ticker: str | None = None,
    cik: str | None = None,
    company_domain: str | None = None,
    lookback_days: SecLookbackDays = 365,
    filing_types: list[SecFilingType] | None = None,
) -> dict[str, Any]:
    try:
        lookback_days = require_int_range(
            lookback_days,
            minimum=1,
            maximum=SEC_MAX_LOOKBACK_DAYS,
            field_name="lookback_days",
        )
        filing_types_applied = _validate_sec_filing_types(filing_types)
    except ValueError as exc:
        return source_failure("SEC EDGAR", str(exc))

    logger.info(f"Fetching SEC EDGAR filings for company={company_name}, ticker={stock_ticker}, cik={cik}")

    if not cik:
        if stock_ticker:
            cik = await _search_cik_by_ticker(stock_ticker)
        elif company_name:
            cik_result = await _search_cik_by_name(company_name)
            if cik_result is _AMBIGUOUS_CIK_MATCH:
                return source_failure(
                    "SEC EDGAR",
                    f"Multiple SEC registrants match '{company_name}'; retry with stock_ticker or cik.",
                )
            cik = cik_result
        else:
            return source_failure("SEC EDGAR", "Must provide company_name, stock_ticker, or cik")

    if not cik:
        domain_hint = f", domain={company_domain}" if company_domain else ""
        return source_failure(
            "SEC EDGAR",
            f"Could not find CIK for company={company_name}, ticker={stock_ticker}{domain_hint}",
        )

    submissions_url = f"{SEC_BASE_URL}/submissions/CIK{cik.zfill(10)}.json"

    await _rate_limit()
    try:
        async with httpx.AsyncClient(timeout=SEC_REQUEST_TIMEOUT_SECONDS) as client:
            headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
            response = await client.get(submissions_url, headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as e:
        error_msg = _redact_sec_diagnostic(f"HTTP {e.response.status_code}: {e}")
        logger.warning(f"SEC EDGAR HTTP error: {error_msg}")
        return source_failure("SEC EDGAR", error_msg)
    except httpx.RequestError as e:
        error_msg = redact_transport_error(e, _redact_sec_diagnostic)
        logger.warning(f"SEC EDGAR transport error: {error_msg}")
        return source_failure("SEC EDGAR", error_msg)
    except ValueError as e:
        error_msg = redact_transport_error(e, _redact_sec_diagnostic)
        logger.warning(f"SEC EDGAR decode error: {error_msg}")
        return source_failure("SEC EDGAR", error_msg)

    filings = _parse_sec_filings(data, filing_types_applied, lookback_days)

    return {
        "success": True,
        "source": "SEC EDGAR",
        "company_name": data.get("name"),
        "cik": cik,
        "filing_types_applied": filing_types_applied,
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
    }


async def _search_cik_by_ticker(ticker: str) -> str | None:
    """Search for CIK using stock ticker."""
    try:
        # Fixed: Use www.sec.gov instead of data.sec.gov
        url = "https://www.sec.gov/files/company_tickers.json"
        await _rate_limit()
        async with httpx.AsyncClient(timeout=SEC_REQUEST_TIMEOUT_SECONDS) as client:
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
        logger.error(f"Failed to search CIK by ticker: {_redact_sec_diagnostic(e)}")
        return None


async def _search_cik_by_name(company_name: str) -> str | _AmbiguousCikMatch | None:
    """Search for CIK using company name."""
    try:
        # Fixed: Use www.sec.gov instead of data.sec.gov
        url = "https://www.sec.gov/files/company_tickers.json"
        await _rate_limit()
        async with httpx.AsyncClient(timeout=SEC_REQUEST_TIMEOUT_SECONDS) as client:
            headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            tickers = response.json()

        company_norm = _normalize_sec_company_name(company_name)
        if not company_norm:
            return None

        candidates: list[dict[str, Any]] = []
        for entry in tickers.values():
            entry_title = entry.get("title", "")
            if _is_strong_sec_name_match(company_norm, entry_title):
                candidates.append(entry)

        if len(candidates) == 1:
            entry = candidates[0]
            logger.info(f"Found CIK match: {entry.get('title')} (CIK: {entry.get('cik_str')})")
            return str(entry.get("cik_str"))

        if len(candidates) > 1:
            exact_candidates = [
                entry
                for entry in candidates
                if _normalize_sec_company_name(str(entry.get("title") or "")) == company_norm
            ]
            if len(exact_candidates) == 1:
                entry = exact_candidates[0]
                logger.info(f"Found CIK match: {entry.get('title')} (CIK: {entry.get('cik_str')})")
                return str(entry.get("cik_str"))
            logger.warning(f"Ambiguous CIK matches for company: {company_name}")
            return _AMBIGUOUS_CIK_MATCH

        logger.warning(f"Could not find CIK for company: {company_name}")
        return None

    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.error(f"Failed to search CIK by name: {_redact_sec_diagnostic(e)}")
        return None


def _normalize_sec_company_name(value: str) -> str:
    tokens = _SEC_NAME_TOKEN_RE.findall(value.lower().replace("&", " and "))
    while tokens and tokens[0] == "the":
        tokens.pop(0)
    while tokens and tokens[-1] in _SEC_COMPANY_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _is_strong_sec_name_match(company_norm: str, entry_title: str) -> bool:
    entry_norm = _normalize_sec_company_name(entry_title)
    if not company_norm or not entry_norm:
        return False
    if entry_norm == company_norm:
        return True

    company_tokens = company_norm.split()
    entry_tokens = entry_norm.split()
    if len(company_tokens) < 2:
        return False
    return entry_tokens[: len(company_tokens)] == company_tokens


def _redact_sec_diagnostic(value: Any) -> str:
    return redact_text(str(value), max_chars=500)


def _validate_sec_filing_types(filing_types: list[SecFilingType] | None) -> list[str]:
    if filing_types is None:
        return list(SEC_DEFAULT_FILING_TYPES)
    if not isinstance(filing_types, list):
        raise ValueError("filing_types must be a list of SEC form types")
    if not filing_types:
        raise ValueError("filing_types must include at least one SEC form type")

    invalid = [
        form_type if isinstance(form_type, str) else repr(form_type)
        for form_type in filing_types
        if form_type not in SEC_ALLOWED_FILING_TYPES
    ]
    if invalid:
        raise ValueError(
            f"Invalid filing_types: {', '.join(invalid)}. Allowed values: {', '.join(sorted(SEC_ALLOWED_FILING_TYPES))}"
        )
    return list(filing_types)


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
_rate_limit_lock = asyncio.Lock()


async def _rate_limit():
    """Enforce SEC rate limit of 10 requests per second."""
    global _last_request_time
    async with _rate_limit_lock:
        now = datetime.now(timezone.utc).timestamp()
        elapsed = now - _last_request_time

        if elapsed < _min_request_interval:
            await asyncio.sleep(_min_request_interval - elapsed)

        _last_request_time = datetime.now(timezone.utc).timestamp()
