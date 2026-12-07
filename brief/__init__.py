"""
Daily Brief orchestrator: generate_daily_brief(uid) -> dict
"""
import asyncio
import logging
from datetime import datetime
from urllib.parse import urlparse

from qdrant_client.models import Direction, FieldCondition, Filter, MatchValue, OrderBy

from brief.buy_wait_signal import generate_signal
from brief.macro_news_brief import get_macro_alerts_for_portfolio
from brief.portfolio_news_summary import generate_portfolio_summary
from brief.portfolio_pnl import compute_portfolio_snapshot
from data.firestore_client import (
    get_portfolio,
    get_todays_brief,
    store_brief,
)
from data.news_fetcher import fetch_and_store_ticker_news, fetch_macro_news
from data.qdrant_client import client

log = logging.getLogger("marketmind.brief")

_BAD_URL_PATTERNS = [
    "consent.yahoo.com", "consent.", "login.",
    "signin.", "subscribe.", "paywall.", "javascript:",
]


def _is_valid_url(url: str) -> bool:
    if not url:
        return False
    return not any(p in url.lower() for p in _BAD_URL_PATTERNS)


def _extract_domain(url: str) -> str:
    try:
        return urlparse(url).netloc.removeprefix("www.")
    except Exception:
        return ""


def _recent_ticker_news(ticker: str, limit: int = 10, with_url_only: bool = False) -> list[dict]:
    """Most recent stored articles for a ticker, newest first."""
    must = [FieldCondition(key="tickers", match=MatchValue(value=ticker))]
    if with_url_only:
        must.append(FieldCondition(key="has_url", match=MatchValue(value=True)))
    results, _ = client.scroll(
        "news_articles",
        scroll_filter=Filter(must=must),
        limit=limit,
        with_payload=True,
        order_by=OrderBy(key="published_at", direction=Direction.DESC),
    )
    return [r.payload for r in results]


def _news_digest(articles: list[dict]) -> dict:
    """
    Condense a ticker's articles into the {summary, sentiment_label} dict
    that generate_signal expects.
    """
    if not articles:
        return {"summary": "", "sentiment_label": "neutral"}
    lines = []
    for a in articles[:6]:
        desc = (a.get("description") or "")[:200]
        lines.append(f"[{a.get('published_date', '')}] {a.get('headline', '')} — {desc}")
    scores = [a["sentiment_score"] for a in articles if isinstance(a.get("sentiment_score"), (int, float))]
    avg = sum(scores) / len(scores) if scores else 5.0
    label = "bullish" if avg > 5.5 else "bearish" if avg < 4.5 else "neutral"
    return {"summary": "\n".join(lines), "sentiment_label": label}


def _macro_for_ticker(ticker: str, macro_alerts: list[dict]) -> list[dict]:
    """Macro alerts that name this ticker; fall back to the top alerts."""
    named = [
        m for m in macro_alerts
        if ticker in (m.get("why_matters", "") + " " + m.get("headline", ""))
    ]
    return named or macro_alerts[:3]


async def generate_daily_brief(uid: str, skip_fetch: bool = False) -> dict:
    """
    skip_fetch=True when the caller (the daily pipeline) has already fetched
    news for every ticker, so it isn't fetched a second time.
    """
    cached = get_todays_brief(uid)
    if cached:
        return cached

    portfolio = get_portfolio(uid)

    if not portfolio:
        return {
            "empty":   True,
            "message": "Add stocks to your portfolio to get a daily brief.",
        }

    tickers = [h["ticker"] for h in portfolio]

    # Phase 1: fetch all news in parallel (failures don't stop the brief)
    if not skip_fetch:
        await asyncio.gather(
            *[fetch_and_store_ticker_news(t) for t in tickers],
            fetch_macro_news(),
            return_exceptions=True,
        )

    # Phase 2: compute P&L
    pnl = await asyncio.to_thread(compute_portfolio_snapshot, portfolio)
    holdings_with_prices = pnl["holdings"]

    # Fetch news articles per ticker from Qdrant (10 most recent each).
    # If Qdrant is unreachable, still build the brief (P&L, RSS macro alerts,
    # price-based signals) and flag it, instead of crashing the page.
    news_by_ticker: dict[str, list] = {}
    news_unavailable = False
    try:
        for ticker in tickers:
            news_by_ticker[ticker] = await asyncio.to_thread(_recent_ticker_news, ticker)
    except Exception as e:
        log.error(f"Qdrant news lookup failed: {e}")
        news_unavailable = True
        news_by_ticker = {t: [] for t in tickers}

    # Phase 3: the summary runs while macro alerts are scored; signals need
    # the macro alerts, so they start once those are ready.
    summary_task = asyncio.create_task(
        generate_portfolio_summary(holdings_with_prices, news_by_ticker)
    )
    macro_alerts = await get_macro_alerts_for_portfolio(holdings_with_prices)
    signals_list = await asyncio.gather(*[
        generate_signal(
            h,
            _news_digest(news_by_ticker.get(h["ticker"], [])),
            _macro_for_ticker(h["ticker"], macro_alerts),
        )
        for h in holdings_with_prices
    ])
    portfolio_summary = await summary_task

    # Collect sources per ticker.
    # Priority: articles actually fed to the LLM (news_by_ticker) with valid URLs.
    # Supplemented via a Qdrant scroll to reach at least 6 per ticker.
    sources_by_ticker: dict[str, list] = {}
    for ticker in tickers:
        seen_urls: set[str] = set()
        ticker_sources: list[dict] = []

        # 1 — articles that were used to generate the brief
        for a in news_by_ticker.get(ticker, []):
            url = a.get("url") or ""
            if url and _is_valid_url(url) and url not in seen_urls:
                seen_urls.add(url)
                ticker_sources.append({
                    "headline":    a.get("headline", ""),
                    "url":         url,
                    "source_name": a.get("source_name", ""),
                    "domain":      _extract_domain(url),
                    "published_at": a.get("published_date", ""),
                })

        # 2 — supplement until we have at least 6
        if len(ticker_sources) < 6 and not news_unavailable:
            try:
                extra = await asyncio.to_thread(
                    _recent_ticker_news, ticker, 20, True
                )
            except Exception as e:
                log.error(f"Qdrant source lookup failed for {ticker}: {e}")
                extra = []
            for a in extra:
                if len(ticker_sources) >= 8:
                    break
                url = a.get("url") or ""
                if url and _is_valid_url(url) and url not in seen_urls:
                    seen_urls.add(url)
                    ticker_sources.append({
                        "headline":    a.get("headline", ""),
                        "url":         url,
                        "source_name": a.get("source_name", ""),
                        "domain":      _extract_domain(url),
                        "published_at": a.get("published_date", ""),
                    })

        sources_by_ticker[ticker] = ticker_sources

    # Flat list kept for backward compatibility
    unique_sources = [
        {**s, "ticker": ticker}
        for ticker, srcs in sources_by_ticker.items()
        for s in srcs
    ]

    signals = {s["ticker"]: s for s in signals_list}

    brief = {
        "generated_at":       datetime.utcnow().isoformat(),
        "portfolio_snapshot": pnl,
        "portfolio_summary":  portfolio_summary,
        "macro_alerts":       macro_alerts,
        "signals":            signals,
        "sources_by_ticker":  sources_by_ticker,
        "sources":            unique_sources,   # flat list — backward compat
        "news_unavailable":   news_unavailable,
    }

    # Don't cache a degraded brief for the whole day — retry on next load.
    if not news_unavailable:
        store_brief(uid, brief)
    return brief
