import threading

import yfinance as yf

# Process-level cache, not st.session_state: get_sector runs inside
# asyncio.to_thread worker threads, which have no Streamlit script context.
# Sectors don't change, so sharing the cache across sessions is safe.
_SECTOR_CACHE: dict[str, str] = {}
_LOCK = threading.Lock()


def get_sector(ticker: str) -> str:
    """Return sector string for a ticker via yfinance."""
    ticker = ticker.upper()
    with _LOCK:
        if ticker in _SECTOR_CACHE:
            return _SECTOR_CACHE[ticker]
    try:
        sector = yf.Ticker(ticker).info.get("sector") or "Unknown"
    except Exception:
        return "Unknown"  # don't cache failures (e.g. a 429) — retry next time
    with _LOCK:
        _SECTOR_CACHE[ticker] = sector
    return sector


def get_sectors_for_portfolio(holdings: list) -> dict[str, str]:
    """Return { ticker: sector } for all holdings."""
    return {h["ticker"]: get_sector(h["ticker"]) for h in holdings}
