import math
from datetime import UTC, datetime

import httpx
import yfinance as yf

from capital_compass.configuration.config import Settings


def quote(symbol: str) -> dict:
    ticker = yf.Ticker(symbol)
    history = ticker.history(period="1mo", auto_adjust=False, raise_errors=True)
    if history.empty:
        raise ValueError(f"No Yahoo Finance price history for {symbol}.")
    last = history.iloc[-1]
    price = float(last["Close"])
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"Yahoo Finance returned an invalid price for {symbol}.")
    metadata = ticker.history_metadata
    price_at = history.index[-1].to_pydatetime()
    now = datetime.now(UTC)
    if price_at.tzinfo is None or price_at > now:
        raise ValueError("Yahoo Finance price timestamp is missing a timezone or is in the future.")
    return {
        "symbol": symbol.upper(),
        "name": metadata.get("shortName") or metadata.get("longName"),
        "asset_type": metadata.get("instrumentType"),
        "currency": metadata.get("currency"),
        "close": price,
        "volume": int(last["Volume"]),
        "price_as_of": history.index[-1].isoformat(),
        "retrieved_at": datetime.now(UTC).isoformat(),
        "provider": "Yahoo Finance",
        "data_kind": "historical",
        "timezone": str(price_at.tzinfo),
        "data_quality": "stale" if (now - price_at).days > 4 else "historical",
        "url": f"https://finance.yahoo.com/quote/{symbol}/",
        "limitations": "Daily historical close, not an executable or real-time quote.",
    }


def search(settings: Settings, query: str) -> dict:
    key = settings.tavily_api_key.get_secret_value()
    if not key:
        raise ValueError("Configure TAVILY_API_KEY to enable web search.")
    with httpx.Client(timeout=40) as client:
        response = client.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "max_results": 5, "include_answer": False},
        )
        response.raise_for_status()
        return {
            "retrieved_at": datetime.now(UTC).isoformat(),
            "results": [
                {"title": r["title"], "url": r["url"], "content": r["content"][:3000]}
                for r in response.json()["results"]
            ],
        }
