"""Alpaca Markets integration constants shared by probes and customer tools."""

ALPACA_INTEGRATION_ID = "alpaca"
ALPACA_DISPLAY_NAME = "Alpaca Markets"
ALPACA_PAPER_API_BASE = "https://paper-api.alpaca.markets"
ALPACA_ACCOUNT_ENDPOINT = f"{ALPACA_PAPER_API_BASE}/v2/account"

__all__ = [
    "ALPACA_ACCOUNT_ENDPOINT",
    "ALPACA_DISPLAY_NAME",
    "ALPACA_INTEGRATION_ID",
    "ALPACA_PAPER_API_BASE",
]
